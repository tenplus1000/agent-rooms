"""Claude Code 自己寫進對話紀錄、會影響使用者用法的東西。

1. 帳號擁有者紀錄（清掉）：Claude Code 會在紀錄裡寫 session-owner（這段對話屬於哪個帳號），開過 Remote Control
   的還有 bridge-session。之後用另一個帳號 resume，它讀到這些就擋下來，只給「離開／換登入／複製一份」。
   對話檔在本機、兩個帳號共用同一個 projects 資料夾，換帳號是使用者自己的選擇，所以對話沒人開著、閒置一陣子之後
   就把這兩種紀錄拿掉，下次用哪個帳號開都能接著用。拿掉的行連同行號存起來（保留 7 天），要還原照行號插回去。
   預設關閉（ROOMS_CLEAR_SESSION_OWNER=1 才刪）：刪掉後 Remote Control 不再顯示接回之前的紀錄，改用下面的 prepare／claim 在接回前原地改寫帳號。

2. 默默改掉的東西（回報）：工具被拿掉（deferred_tools_delta 的 removedNames）、內建子代理加進來
   （agent_listing_delta 的 builtInTypes）、紀錄裡出現沒看過的紀錄種類、新的版本號。第一次掃當基準不回報，
   之後同一件只報一次。2026-11-05 主對話的 WebFetch 被換成 web-fetch 子代理，紀錄裡當下就有
   removedNames: ["WebFetch"]，使用者一個月後才撞到。

3. Codex 對話的建立者帳號（清掉）：Codex 從 2026-09-26 起（對話清單資料庫的第 56 號設定 threads creator identity）
   在每個對話記下是哪個帳號開的（creator_user_id、creator_account_id），resume 選單只列目前帳號開的。
   兩個帳號共用同一份對話清單（config.toml 的 sqlite_home）時，就變成各看各的。清空這兩欄，兩個帳號都看得到
   全部；清掉的值記在 codex-creators.jsonl，可以照 id 寫回去。ROOMS_CLEAR_CODEX_CREATOR=0 關掉。
"""
import sqlite3
import glob
import json
import os
import re
import time

from rooms.i18n import tr

STRIP_PREFIXES = (b'{"type":"session-owner"', b'{"type":"bridge-session"')
IDLE = 10                  # 紀錄檔這麼久沒寫入、也沒有程式開著這個對話，才動它（使用者關掉換帳號重開大多在 30 秒內）
KEEP = 7 * 86400           # 拿掉的行留多久
STATE_DIR = os.path.expanduser(os.environ.get("ROOMS_STATE_DIR", "~/.local/state/agent-rooms"))
TYPE_AT_START = re.compile(rb'^\{"type":\s*"([A-Za-z0-9_-]+)"')
VERSION = re.compile(rb'"version":\s*"(\d+\.\d+\.\d+)"')


def enabled():
    return os.environ.get("ROOMS_CLEAR_SESSION_OWNER", "0").strip().lower() in ("1", "on", "true", "yes")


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
        if any(text.startswith('{"type":"bridge-session"') for _, text in removed):
            _remember_rc(os.path.basename(path)[:-len(".jsonl")])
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


# ── 1b. 換帳號接回：開視窗前把帳號紀錄改成這次要用的帳號 ─────────────────
# 刪掉帳號紀錄雖然不再擋，但 Claude Code 也證明不了舊訊息屬於誰：之後開 Remote Control 會新開一個連線，
# 手機上不顯示接回之前的紀錄。改成在接回前，把每一行的帳號欄位都寫成這次要開的帳號，一行都不刪，
# 它看到的就是同一個帳號從頭用到尾，電腦上不擋、手機上紀錄也在（2026-12-18 拿補助主持實測過）。
OWNER_FIELDS = (("accountUuid", "organizationUuid"), ("ownerAccountUuid", "ownerOrganizationUuid"))
BLANK_RC_NOTE = "earlier messages on your other devices"


def account_of(home):
    """這個帳號資料夾登入的是哪個帳號：(accountUuid, organizationUuid)；讀不到回 None。
    用 CLAUDE_CONFIG_DIR 的帳號，設定在那個資料夾裡的 .claude.json；預設的 ~/.claude 放在家目錄的 ~/.claude.json。"""
    home = home.rstrip("/")
    places = [os.path.join(home, ".claude.json")]
    if os.path.basename(home) == ".claude":
        places.append(os.path.join(os.path.dirname(home), ".claude.json"))
    for path in places:
        try:
            with open(path, encoding="utf-8") as fh:
                acct = json.load(fh).get("oauthAccount") or {}
        except (OSError, ValueError):
            continue
        if acct.get("accountUuid"):
            return acct["accountUuid"], acct.get("organizationUuid") or ""
    return None


def switch_enabled(homes):
    """ROOMS_ACCOUNT_SWITCH=1／0 強制開關；沒設就看這台有沒有兩個以上的 Claude 帳號（只有一個時用不到，也就不動紀錄）。"""
    forced = os.environ.get("ROOMS_ACCOUNT_SWITCH", "").strip().lower()
    if forced in ("1", "on", "true", "yes"):
        return True
    if forced in ("0", "off", "false", "no"):
        return False
    return len({a[0] for a in (account_of(h) for h in homes) if a}) >= 2


# ── 1c. 一次讀過對話檔：帳號欄位在哪、最後是哪個帳號、Remote Control 最後是開是關 ─────────────
# 對話檔可以到幾百 MB，整份讀進來再寫回會塞滿檔案快取、把記憶體切碎（小記憶體的 WSL 會因此連不進去）。
# 帳號 UUID 改前改後一樣長，所以只要找出那幾個欄位的位元組位置，原地覆蓋就好：逐塊讀、不留快取，
# 寫的時候只動那幾個位置，其他位元組、檔案長度、修改時間都不變。
SCAN_CHUNK = 1 << 20
LINE_LIMIT = 65536        # 帳號紀錄、RC 狀態紀錄都是短行；比這長的行（貼圖、工具輸出）不用看，也不留在記憶體
FIELD = re.compile(rb'"(accountUuid|organizationUuid|ownerAccountUuid|ownerOrganizationUuid)":\s*"([^"\\]*)"')
CREDENTIAL_ORG = re.compile(rb'"type":\s*"credential_org"\s*,\s*"organizationUuid":\s*"([^"\\]*)"')
PRE_COMPACT_ORGS = re.compile(rb'"preCompactOrganizations":\s*\[([^\]]*)\]')
UUID_IN_LIST = re.compile(rb'"([0-9a-f-]{36})"')
RC_ON = "/remote-control is active"
RC_OFF = "Remote Control disconnected."


def _drop_cache(fd):
    """讀完（寫完）請系統不要留這個檔的快取；沒有 posix_fadvise 的系統（macOS）略過。"""
    advise = getattr(os, "posix_fadvise", None)
    if advise is None:
        return
    try:
        advise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    except (OSError, AttributeError):
        pass


def _rc_state(line):
    """這一行是 RC 狀態紀錄就回 True（開）／False（關），不是回 None。用 JSON 認種類，對話內容裡引用到同樣的字不算。"""
    if b"bridge_status" not in line and b"Remote Control disconnected" not in line:
        return None
    try:
        row = json.loads(line)
    except ValueError:
        return None
    if not isinstance(row, dict) or row.get("type") != "system":
        return None
    content = row.get("content")
    content = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    if row.get("subtype") == "bridge_status" and RC_ON in content:
        return True
    if row.get("subtype") == "local_command" and RC_OFF in content:
        return False
    return None


def scan(path, rc_from=0):
    """逐塊讀過一次對話檔。回 dict：
    fields：[(行開頭位置, [(欄位名, 值的位元組位置, 原本的值 bytes), …])]，session-owner／bridge-session 每行一筆；
    owner：最後一個 session-owner 的 accountUuid（沒有回 None）；
    remote_control：最後一筆 RC 狀態（開著 True；關掉或從來沒有 False）。WSL 當掉時最後一筆會留在開著。
    rc_from：只看這個位元組位置之後的 RC 狀態（上次換帳號時記下的檔案長度；換帳號之前那個帳號開的 RC 不算）。"""
    out = {"fields": [], "owner": None, "remote_control": False, "bridges": [], "bridge": None}

    def handle(start, line):
        if line.startswith(STRIP_PREFIXES):
            try:
                row = json.loads(line)
            except ValueError:
                return
            found = [(m.group(1).decode(), start + m.start(2), m.group(2)) for m in FIELD.finditer(line)]
            if found:
                out["fields"].append((start, found))
            if row.get("type") == "session-owner" and row.get("accountUuid"):
                out["owner"] = row["accountUuid"]
            if row.get("type") == "bridge-session":
                out["bridge"] = row.get("bridgeSessionId") or None      # 空的＝RC 關掉了（斷線時寫的）
                if out["bridge"] and out["bridge"] not in out["bridges"]:
                    out["bridges"].append(out["bridge"])
            return
        if b'"credential_org"' in line:
            # 每次登入用的組織也記在對話裡（attachment 的 credential_org）。混著別的帳號的組織時，
            # 開新的 Remote Control 連線不會同步之前的訊息，所以也要改成這次的帳號（實測過）。
            try:
                att = json.loads(line).get("attachment") or {}
            except ValueError:
                att = {}
            if att.get("type") == "credential_org":
                m = CREDENTIAL_ORG.search(line)
                if m:
                    out["fields"].append((start, [("organizationUuid", start + m.start(1), m.group(1))]))
            return
        if b'"preCompactOrganizations"' in line:
            # 自動壓縮那一行記著「壓縮前的訊息屬於哪個組織」。跟這次登入的組織不一樣時，Remote Control 不顯示舊訊息
            # （跳「may be from a different account or organization」），所以也要改（2026-12-20：只漏這三行就不顯示）
            try:
                kind = json.loads(line).get("subtype")
            except ValueError:
                kind = None
            m = PRE_COMPACT_ORGS.search(line) if kind == "compact_boundary" else None
            if m:
                out["fields"].append((start, [("organizationUuid", start + m.start(1) + u.start(1), u.group(1))
                                              for u in UUID_IN_LIST.finditer(m.group(1))]))
        state = _rc_state(line)
        if state is not None and start >= rc_from:
            out["remote_control"] = state

    with open(path, "rb") as fh:
        pos, line_start, buf, skipping = 0, 0, bytearray(), False
        while True:
            chunk = fh.read(SCAN_CHUNK)
            if not chunk:
                break
            i = 0
            while True:
                j = chunk.find(b"\n", i)
                end = len(chunk) if j < 0 else j + 1
                if not skipping:
                    if len(buf) + end - i > LINE_LIMIT:
                        skipping = True
                        buf.clear()
                    else:
                        buf += chunk[i:end]
                if j < 0:
                    break
                if not skipping:
                    handle(line_start, bytes(buf))
                buf.clear()
                skipping = False
                line_start = pos + j + 1
                i = j + 1
            pos += len(chunk)
        if buf and not skipping:
            handle(line_start, bytes(buf))            # 最後一行沒有換行（還在寫）：解得開才算
        _drop_cache(fh.fileno())
    return out


def rewrite(path, info, acct):
    """照 scan 的結果把帳號欄位原地覆蓋成 acct=(accountUuid, organizationUuid)。回 (改了幾行, [跳過的行開頭位置])。
    新舊值長度不同（不該發生）或檔案在那個位置已經不是原本的值，整行跳過不寫。不改修改時間。"""
    want = {"accountUuid": acct[0], "ownerAccountUuid": acct[0],
            "organizationUuid": acct[1], "ownerOrganizationUuid": acct[1]}
    plan, skipped = [], []
    for start, found in info["fields"]:
        writes = [(at, old, want[key].encode("utf-8")) for key, at, old in found if want[key].encode("utf-8") != old]
        if not writes:
            continue
        if any(len(new) != len(old) for _, old, new in writes):
            skipped.append(start)
            continue
        plan.append((start, writes))
    if not plan:
        return 0, skipped
    st = os.stat(path)
    changed = 0
    fd = os.open(path, os.O_RDWR)
    try:
        for start, writes in plan:
            if any(os.pread(fd, len(old), at) != old for at, old, _ in writes):
                skipped.append(start)
                continue
            for at, _, new in writes:
                os.pwrite(fd, new, at)
            changed += 1
        _drop_cache(fd)
    finally:
        os.close(fd)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))       # 不改修改時間：resume 清單的順序照舊
    return changed, skipped


SWITCH_FILE = "account-switches.json"


def prepare(path, home, homes=None, log=print):
    """開這個對話之前：讀一次檔，決定要不要帶 --remote-control，再把帳號紀錄改成 home 登入的帳號。
    回 {"changed": 改了幾行, "skipped": 跳過的行, "remote_control": 要不要帶, "same_account": 是不是同帳號}。
    RC 規則：要開的帳號跟最後一個 session-owner 一樣（或沒有任何 session-owner、或讀不到要開的帳號）算同帳號，
    照最後一筆 RC 狀態；換帳號不帶（Claude Code 換帳號接上 RC 的行為沒把握，讓使用者自己開）。
    判斷用的是改寫之前讀到的帳號。"""
    switches = _load(SWITCH_FILE, {})
    mark = switches.get(os.path.basename(path)) or {}
    info = scan(path, mark.get("offset", 0))
    acct = account_of(home)
    same = info["owner"] is None or acct is None or info["owner"] == acct[0]
    if acct and not same:
        # 換帳號：記下現在的檔案長度。之後用同一個帳號接回時，只看這之後的 RC 狀態——帳號紀錄會被改成新帳號，
        # 不記的話下次就看不出換過，會拿舊帳號最後開著的 RC 當成這個帳號的（2026-12-20 換帳號後第二次開就帶了 RC）
        try:
            switches[os.path.basename(path)] = {"offset": os.path.getsize(path), "account": acct[0]}
            _save(SWITCH_FILE, switches)
        except OSError:
            pass
    result = {"changed": 0, "skipped": [], "remote_control": bool(same and info["remote_control"]), "same_account": same}
    if acct and switch_enabled(homes or [home]):
        result["changed"], result["skipped"] = rewrite(path, info, acct)
        if result["skipped"]:
            log(tr("帳號紀錄長度對不上、沒改"), os.path.basename(path), tr("位置"), result["skipped"])
        if not same:
            n = strip_rc(path)
            if mark is not None and os.path.basename(path) in _load(SWITCH_FILE, {}):
                marks = _load(SWITCH_FILE, {})
                marks[os.path.basename(path)]["offset"] = 0       # RC 紀錄都拿掉了：之後寫的全是這個帳號的
                _save(SWITCH_FILE, marks)
            if n:
                log(tr("換帳號：拿掉紀錄裡的 RC 連線與開關紀錄"), os.path.basename(path), n, tr("行"))
            forget_links(info.get("bridges") or (), home, log=log, name=os.path.basename(path))
    return result


RC_NOTE = "earlier messages on your other devices"


def _rc_record(line, after_rc_command):
    """這一行是不是 RC 的紀錄：連線（bridge-session）、「RC 已開啟」、「不顯示舊訊息」、使用者打 /remote-control 和它的輸出。"""
    if line.startswith(b'{"type":"bridge-session"'):
        return True
    if b'"type":"system"' not in line[:200] and b'"system"' not in line:
        return False
    if (b"bridge_status" not in line and b"remote-control" not in line and b"Remote Control" not in line
            and not after_rc_command):
        return False
    try:
        row = json.loads(line)
    except ValueError:
        return False
    if not isinstance(row, dict) or row.get("type") != "system":
        return False
    content = row.get("content")
    content = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    sub = row.get("subtype")
    if sub == "bridge_status":
        return True
    if sub == "informational" and RC_NOTE in content:
        return True
    if sub == "local_command" and ("/remote-control" in content or RC_OFF in content
                                   or (after_rc_command and "local-command-stdout" in content)):
        return True
    return False


PARENT_KEY = re.compile(rb'(?<!\\)"(parentUuid|logicalParentUuid)":(null|"([0-9a-fA-F-]{36})")')


def _relink(line, gone):
    """這一行的 parentUuid／logicalParentUuid 指向被拿掉的行，就改接到那行自己的 parent。
    回 (新的行, [[欄名, 原值, 新值], ...])；沒改回 (line, [])。只看 JSON 最外層的欄位（字串裡的會被跳脫，不會命中）。"""
    changes, out, last = [], [], 0
    for m in PARENT_KEY.finditer(line):
        uid = m.group(3)
        if uid is None or uid.decode() not in gone:
            continue
        new = gone[uid.decode()]
        value = b"null" if new is None else b'"' + new.encode() + b'"'
        out.append(line[last:m.start(2)])
        out.append(value)
        last = m.end(2)
        changes.append([m.group(1).decode(), uid.decode(), new])
    if not changes:
        return line, []
    out.append(line[last:])
    return b"".join(out), changes


def strip_rc(path):
    """換帳號開之前：拿掉紀錄裡所有 RC 的紀錄（連線、開關、「不顯示舊訊息」），讓 Claude Code 當成這段對話從沒開過 RC。
    RC 連線在伺服器上屬於開它的帳號；紀錄裡只要還有別的帳號開的連線，換帳號後開 RC 就是一條不補舊訊息的連線
    （noHistoryBackfill），手機上看不到之前的對話。2026-12-20 兩個帳號各實測過：拿光之後自己開 RC，舊對話都看得到。
    Claude Code 會把下一則訊息的 parentUuid 接在 bridge_status／local_command 這些行後面；整行拿掉時，
    指向它的後續行要改接到它自己的 parent（連續拿掉的一路往上接），不然對話鏈斷掉，resume 只載到斷點之後
    （畫面出現「Earlier messages in this session weren't loaded」，模型也看不到前面；2026-12-22 340／355 都實測過）。
    逐塊讀寫、不留快取；拿掉的行連同行號、改接過的行的原值存在 rc-strip/，可以用 restore() 放回。不改修改時間。回拿掉幾行。"""
    st = os.stat(path)
    removed, relinked, gone, tmp, after_cmd = [], [], {}, path + ".rc-strip.tmp", False
    with open(path, "rb") as src, open(tmp, "wb") as out:
        for no, line in enumerate(src, 1):
            if len(line) <= LINE_LIMIT and _rc_record(line, after_cmd):
                removed.append([no, line.decode("utf-8", "replace")])
                after_cmd = b"/remote-control" in line and b"command-name" in line
                try:
                    row = json.loads(line)
                except ValueError:
                    row = None
                if isinstance(row, dict) and isinstance(row.get("uuid"), str):
                    parent = row.get("parentUuid")
                    gone[row["uuid"]] = gone.get(parent, parent) if isinstance(parent, str) else None
                continue
            after_cmd = False
            if gone and b"arentUuid" in line:
                line, changes = _relink(line, gone)
                if changes:
                    relinked.append([no, changes])
            out.write(line)
        _drop_cache(src.fileno())
        out.flush()
        _drop_cache(out.fileno())
    if not removed:
        os.remove(tmp)
        return 0
    os.makedirs(os.path.join(STATE_DIR, "rc-strip"), exist_ok=True)
    keep = os.path.join(STATE_DIR, "rc-strip", f"{os.path.basename(path)}.{int(time.time())}.removed.json")
    with open(keep, "w", encoding="utf-8") as fh:
        json.dump({"path": path, "removed": removed, "relinked": relinked}, fh, ensure_ascii=False)
    os.chmod(tmp, st.st_mode & 0o7777)
    os.replace(tmp, path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    return len(removed)


def _unlink(line, changes):
    """把 strip_rc 改接過的 parent 欄位放回原值（restore 用）。"""
    for key, old, new in changes:
        cur = b"null" if new is None else b'"' + new.encode() + b'"'
        line = line.replace(b'"' + key.encode() + b'":' + cur, b'"' + key.encode() + b'":"' + old.encode() + b'"', 1)
    return line


def forget_links(bridges, home, log=print, name=""):
    """要開的帳號設定裡記著這段對話的 RC 連線（remoteControlChosenLinks、replBridgePlaceholders）就拿掉：
    記著的話，Claude Code 不帶 --remote-control 也會自己接回那條連線。
    remoteControlChosenLinks 舊版是單獨的 cse_ id，2.1.355 起是「cse_… <對話 session id>」一個字串：
    前面那段比紀錄裡的 bridge id，後面那段比這段對話的 session id（紀錄裡的 bridge 行換帳號時已經拿掉過，只能靠它）。
    主帳號有兩個可能的設定檔，每個都檢查：第一個沒記著不代表第二個也沒有。"""
    ids = set(bridges)
    session = name[:-len(".jsonl")] if name.endswith(".jsonl") else ""
    if not ids and not session:
        return

    def ours(link):
        parts = str(link).split()
        return bool(parts) and (parts[0] in ids or (bool(session) and len(parts) > 1 and parts[1] == session))

    places = [os.path.join(home.rstrip("/"), ".claude.json")]
    if os.path.basename(home.rstrip("/")) == ".claude":
        places.append(os.path.join(os.path.dirname(home.rstrip("/")), ".claude.json"))
    for conf in places:
        try:
            with open(conf, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not data.get("oauthAccount"):
            continue
        links = data.get("remoteControlChosenLinks") or []
        held = data.get("replBridgePlaceholders") or {}
        gone = [x for x in links if ours(x)]
        dropped = ids | {x.split()[0] for x in gone if str(x).split()}       # 那條連線的占位也一起拿掉
        if not gone and not (dropped & set(held)):
            continue
        data["remoteControlChosenLinks"] = [x for x in links if not ours(x)]
        data["replBridgePlaceholders"] = {k: v for k, v in held.items() if k not in dropped}
        tmp = conf + ".rooms.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.chmod(tmp, os.stat(conf).st_mode & 0o777)
        os.replace(tmp, conf)
        log(tr("換帳號：拿掉設定裡這段對話的舊 RC 連線"), name, conf,
            sorted({str(x).split()[0] for x in gone} | (dropped & set(held))))


def claim(path, home, homes=None):
    """把這個對話檔裡的帳號紀錄改成 home 登入的帳號（原地覆蓋）。回改了幾行（沒開、讀不到帳號回 0）。不改修改時間。"""
    if not switch_enabled(homes or [home]):
        return 0
    acct = account_of(home)
    if not acct:
        return 0
    return rewrite(path, scan(path), acct)[0]


def repair(path):
    """修回之前被刪過帳號紀錄的對話：照時間倒著放回備份的那幾行，再拿掉「被清空之後才新開的」RC 連線
    （它開的時候證明不了舊訊息屬於誰，手機上一直是空的；拿掉後接回會用回清空前的那個連線）。回 (放回幾行, 拿掉幾行)。"""
    name = os.path.basename(path)
    backups = sorted(glob.glob(os.path.join(STATE_DIR, "owner-strip", name + ".*.removed.json")), reverse=True)
    put = 0
    for b in backups:
        with open(b, encoding="utf-8") as fh:
            put += len(json.load(fh)["removed"])
        restore(b)
        os.replace(b, b + ".restored")
    st = os.stat(path)
    with open(path, encoding="utf-8") as fh:
        lines = fh.readlines()
    note = next((i for i, l in enumerate(lines) if BLANK_RC_NOTE in l and '"informational"' in l), None)
    if note is None:
        return put, 0
    first = {}
    for i, l in enumerate(lines):
        if l.startswith('{"type":"bridge-session"'):
            try:
                first.setdefault(json.loads(l)["bridgeSessionId"], i)
            except (ValueError, KeyError):
                pass
    blank = {b for b, i in first.items() if i > note}
    keep = [l for l in lines if not (l.startswith('{"type":"bridge-session"') and json.loads(l).get("bridgeSessionId") in blank)]
    if len(keep) != len(lines):
        tmp = path + ".repair.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.writelines(keep)
        os.replace(tmp, path)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    return put, len(lines) - len(keep)


def repair_pending(is_open, find, log=print):
    """還有備份沒放回、而且現在沒程式開著的對話：修回去（舊版刪過帳號紀錄的，關掉後自動補）。find(session) 回對話檔路徑。"""
    got = 0
    for b in glob.glob(os.path.join(STATE_DIR, "owner-strip", "*.removed.json")):
        session = os.path.basename(b).split(".jsonl.")[0]
        path = find(session)
        if not path or not os.path.exists(b) or is_open(session):
            continue
        put, drop = repair(path)
        got += 1
        log(tr("放回帳號紀錄"), os.path.basename(path), put, tr("行"), tr("、拿掉空白 RC 連線 {0} 行", drop) if drop else "")
    return got


# bridge-session 行也是「開過 Remote Control」的唯一痕跡：轉送程式重開視窗時照它決定要不要帶
# --remote-control。拿掉之前先把對話 id 記進這份清單，清單不隨備份過期刪掉。
RC_FILE = "remote-control-sessions.json"


def _remember_rc(session):
    got = set(_load(RC_FILE, []))
    if session not in got:
        got.add(session)
        _save(RC_FILE, sorted(got))


def had_remote_control(session):
    """這個對話開過 Remote Control、而 bridge-session 行已經被這裡拿掉了嗎。
    第一次用時，從還留著的備份補登（記清單之前就清過的對話）。"""
    got = _load(RC_FILE, None)
    if got is None:
        got = set()
        for path in glob.glob(os.path.join(STATE_DIR, "owner-strip", "*.removed.json")):
            try:
                with open(path, encoding="utf-8") as fh:
                    info = json.load(fh)
            except (OSError, ValueError):
                continue
            if any(text.startswith('{"type":"bridge-session"') for _, text in info.get("removed", [])):
                got.add(os.path.basename(info["path"])[:-len(".jsonl")])
        _save(RC_FILE, sorted(got))
    return session in set(got)


def restore(removed_json):
    """把拿掉的行照原本的行號插回去（反悔用）。"""
    with open(removed_json, encoding="utf-8") as fh:
        info = json.load(fh)
    path = info["path"]
    st = os.stat(path)                     # 放回去也不改修改時間：resume 清單照它排序
    rows = {no: text for no, text in info["removed"]}
    relinked = {no: changes for no, changes in info.get("relinked") or []}   # 行號是原檔的行號
    tmp = path + ".restore.tmp"
    with open(path, "rb") as src, open(tmp, "wb") as out:
        no = 1
        for line in src:
            while no in rows:
                out.write(rows.pop(no).encode("utf-8")); no += 1
            out.write(_unlink(line, relinked[no]) if no in relinked else line); no += 1
        for n in sorted(rows):
            out.write(rows[n].encode("utf-8"))
    os.replace(tmp, path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))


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
            log(tr("拿掉帳號擁有者紀錄"), os.path.basename(path), n, tr("行"))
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
    lines = [tr("（房間自動偵測 Claude Code 的變動，不是維修打的字）")]
    for kind, what, version, when, name in changes:
        extra = "".join([tr("，版本 {0}", version) if version and kind != "version" else "", tr("，{0}", when[:16]) if when else ""])
        lines.append(tr("- {0}：{1}{2}（紀錄檔 {3}）", tr(LABELS.get(kind, kind)), what, extra, name))
    if any(k == "removed_tool" for k, *_ in changes):
        lines.append(tr("工具被拿掉時，先查 code.claude.com 的文件有沒有關掉的方法（例如 web-fetch 子代理用 permissions.deny 的 Agent(web-fetch) 關）。"))
    return "\n".join(lines)


# ── 3. Codex 對話的建立者帳號 ──────────────────────────────

def codex_enabled():
    return os.environ.get("ROOMS_CLEAR_CODEX_CREATOR", "1").strip().lower() not in ("0", "off", "false", "no")


def codex_databases(homes):
    """各 Codex 帳號的對話清單（config.toml 的 sqlite_home，沒設就在帳號資料夾）；共用的同一份只算一次。"""
    found = {}
    for home in homes:
        root = home
        try:
            with open(os.path.join(home, "config.toml"), encoding="utf-8") as fh:
                m = re.search(r'^\s*sqlite_home\s*=\s*"([^"]+)"', fh.read(), re.M)
            if m:
                root = os.path.expanduser(m.group(1))
        except OSError:
            pass
        for path in glob.glob(os.path.join(root, "state_*.sqlite")):
            try:
                st = os.stat(path)
            except OSError:
                continue
            found.setdefault((st.st_dev, st.st_ino), path)
    return sorted(found.values())


def clear_codex_creators(homes, log=print):
    """清空 threads 的建立者帳號，回清了幾筆。清掉的值先記下來（可以寫回）。"""
    if not codex_enabled():
        return 0
    total = 0
    for db in codex_databases(homes):
        try:
            con = sqlite3.connect(db, timeout=5)
            try:
                cols = {r[1] for r in con.execute("PRAGMA table_info(threads)")}
                if not {"creator_user_id", "creator_account_id"} <= cols:
                    continue
                rows = con.execute("SELECT id, creator_user_id, creator_account_id FROM threads "
                                   "WHERE creator_user_id IS NOT NULL OR creator_account_id IS NOT NULL").fetchall()
                if not rows:
                    continue
                os.makedirs(STATE_DIR, exist_ok=True)
                with open(os.path.join(STATE_DIR, "codex-creators.jsonl"), "a", encoding="utf-8") as fh:
                    for tid, user, account in rows:
                        fh.write(json.dumps({"db": db, "id": tid, "creator_user_id": user,
                                             "creator_account_id": account, "at": time.time()}) + "\n")
                with con:
                    con.executemany("UPDATE threads SET creator_user_id = NULL, creator_account_id = NULL WHERE id = ?",
                                    [(r[0],) for r in rows])
                total += len(rows)
                log(tr("清掉 Codex 對話的建立者帳號"), db, len(rows), tr("筆"))
            finally:
                con.close()
        except sqlite3.Error as error:
            log(tr("清 Codex 建立者帳號失敗"), db, error)
    return total


def restore_codex_creators(path=None):
    """把記下來的建立者帳號寫回去（反悔用）。"""
    path = path or os.path.join(STATE_DIR, "codex-creators.jsonl")
    by_db = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            row = json.loads(line)
            by_db.setdefault(row["db"], []).append((row["creator_user_id"], row["creator_account_id"], row["id"]))
    for db, rows in by_db.items():
        con = sqlite3.connect(db, timeout=5)
        with con:
            con.executemany("UPDATE threads SET creator_user_id = ?, creator_account_id = ? WHERE id = ?", rows)
        con.close()


# Codex 對話檔開頭的 session_meta 也記著帳號（account_scoped、creator_user_id、creator_account_id），
# resume 選單照這個篩；只清資料庫不夠，檔案裡也要拿掉。
META_KEYS = ("account_scoped", "creator_user_id", "creator_account_id")


def _open_files():
    from rooms import procs
    return procs.open_files()


def codex_session_dirs(homes):
    found = {}
    for home in homes:
        for sub in ("sessions", "archived_sessions"):
            path = os.path.join(home, sub)
            if os.path.isdir(path):
                st = os.stat(path)
                found.setdefault((st.st_dev, st.st_ino), path)
    return sorted(found.values())


def strip_codex_meta(homes, log=print, now=None):
    """閒置、沒有程式開著的 Codex 對話檔：拿掉 session_meta 裡的帳號欄位。原本那幾行存在 codex-meta-backup/。"""
    if not codex_enabled():
        return 0
    now = now or time.time()
    seen = _load("codex-meta-seen.json", {})
    todo = []
    for root in codex_session_dirs(homes):
        for path in glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True):
            try:
                st = os.stat(path)
            except OSError:
                continue
            mark = [st.st_size, st.st_mtime_ns]
            if seen.get(path) == mark:
                continue
            with open(path, "rb") as fh:
                head = fh.read(262144)
            if b'"account_scoped"' not in head and b'"creator_account_id"' not in head:
                seen[path] = mark
                continue
            todo.append((path, st))
    opened = _open_files() if todo else set()
    changed = 0
    for path, st in todo:
        if now - st.st_mtime < IDLE or opened is None or os.path.realpath(path) in opened or path in opened:
            continue
        tmp = path + ".meta-strip.tmp"
        old = []
        try:
            with open(path, "rb") as src, open(tmp, "wb") as out:
                for no, line in enumerate(src, 1):
                    if b'"session_meta"' in line[:300] and (b'"account_scoped"' in line or b'"creator_account_id"' in line):
                        try:
                            d = json.loads(line)
                        except ValueError:
                            d = None
                        if d and d.get("type") == "session_meta" and isinstance(d.get("payload"), dict):
                            old.append([no, line.decode("utf-8", "replace")])
                            for k in META_KEYS:
                                d["payload"].pop(k, None)
                            line = (json.dumps(d, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                    out.write(line)
            after = os.stat(path)
            if not old or (after.st_size, after.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
                os.remove(tmp)
                continue
            os.makedirs(os.path.join(STATE_DIR, "codex-meta-backup"), exist_ok=True)
            with open(os.path.join(STATE_DIR, "codex-meta-backup", f"{os.path.basename(path)}.{int(now)}.json"), "w",
                      encoding="utf-8") as fh:
                json.dump({"path": path, "lines": old}, fh, ensure_ascii=False)
            os.chmod(tmp, st.st_mode & 0o7777)
            os.replace(tmp, path)
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))     # 不改修改時間：resume 選單的順序照舊
            st = os.stat(path)
            seen[path] = [st.st_size, st.st_mtime_ns]
            changed += 1
        except OSError:
            try:
                os.remove(tmp)
            except OSError:
                pass
    if changed:
        log(tr("拿掉 Codex 對話檔的帳號欄位"), changed, tr("個檔"))
    _save("codex-meta-seen.json", seen)
    return changed
