"""轉送程式：替房裡的 Codex 監聽，該叫醒時用轉接器送進它的對話。跑在本機，不進 container。

Claude 平常不經過這裡：每一輪結束時 Stop hook 在背景等房間、有人找就叫醒它，做事中途由 PostToolUse hook 補送。
只有視窗關掉了（沒有程式開著那個對話，Stop hook 也跟著沒了）又有人找它時，這裡替它開一個新視窗
接回那個對話（ClaudeWorker），第一句以 REOPEN_MARK 開頭，房間的新訊息由 UserPromptSubmit hook 帶進去。

每個 Codex 一條執行緒：
  1. 對核心長輪詢（只等「該叫醒他」的事件，不推進游標、不算心跳）
  2. 找出這個對話在哪：桌面版、或 WSL 的哪個 Codex 帳號
  3. 問狀態：閒著 → turn/start；正在跑 → turn/steer，但那一輪是使用者剛開的（他三分鐘內在那個
     對話講過話）就等它跑完再送，不插進他的對話；視窗關了（notLoaded、也沒有程式開著它）→
     標成下線、只留訊息，不替他跑一輪、不花額度。使用者回到那個對話打字（acc 的 last_seen 更新）
     就標回線上，留著的一起補送。做完的成員由負責人用 `room off` 標下線，效果一樣。
     負責人或使用者用 `room on` 叫回來的、或 `room spawn` 開的（headless）→ 沒有視窗也在背景載入送進去；
     其他（額度用完、桌面版沒開）→ 記錄、亮燈、過一陣子再試
  4. 使用者按了「立刻送」（listen 回 now）→ 上面這些「等它跑完」都不等，現在就送；背景 Claude 成員見 claude_run.py，
     開著視窗的 Claude 從輸入外殼打進去（見 Worker.type_in、ptyshell.py）
     使用者的私訊不看上面這些：沒有視窗就在背景跑一輪，回答貼回私訊（Claude 在 ClaudeWorker.private，Codex 在 deliver）。
     房間訊息照舊：Claude 開視窗接回、Codex 標下線
  5. 送成功才 ack；送出後結果不確定 → 也 ack（不自動重送），記錄並亮燈，請使用者查紀錄

每一次叫醒、插話、延後、擋下都寫進核心的 deliveries.jsonl。
"""

import contextlib
import datetime
import fcntl
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from rooms import claude_run, i18n, isolate, paths, perms, procs, ptyshell, remote, turntext, win_claude, worktree
from rooms.i18n import tr
from rooms.identity import REOPEN_MARK, USER, USER_NAME, owner_label

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = os.environ.get("ROOMS_URL", "http://127.0.0.1:8775")
ACC_SESSIONS = str(paths.acc_sessions())
DESKTOP = os.path.join(ROOT, "adapters", "codex_desktop", "codex-desktop")
CLI = os.path.join(ROOT, "adapters", "codex_cli", "codex-cli")
# 桌面版的紀錄在 Windows。WSL 上可以有好幾個 Codex 帳號（各自的 CODEX_HOME），它們可能共用同一個
# sessions 資料夾，所以帳號不能從紀錄放哪判斷，要直接問每個帳號的 daemon。
DESKTOP_SESSIONS = str(paths.desktop_codex_sessions() or "/nonexistent")
WSL_SESSIONS = os.path.expanduser("~/.codex/sessions")
# ROOMS_CODEX_HOMES：用冒號分隔的 CODEX_HOME 清單（第一個優先）；每一項可以寫成「名字=路徑」，
# 名字給 `room spawn --account` 用，沒寫就是資料夾名稱。沒設就只有 ~/.codex
NAMES = {}
for _entry in (os.environ.get("ROOMS_CODEX_HOMES", "").strip() or "~/.codex").split(":"):
    if _entry.strip():
        _name, _, _path = _entry.strip().rpartition("=")
        _path = os.path.expanduser(_path)
        NAMES[_path] = _name or os.path.basename(_path)
ACCOUNTS = list(NAMES)
# ROOMS_SPAWN_ACCOUNTS：`room spawn` 開新對話時挑帳號的順序（用名字，冒號分隔）；沒設就照 ACCOUNTS
SPAWN_ORDER = [n for n in os.environ.get("ROOMS_SPAWN_ACCOUNTS", "").split(":") if n.strip()]
# 選用：放著 codexquota.py（read(codex_home) → 五小時／一週用量百分比）的資料夾，用來挑還有額度的帳號
QUOTA_HELPER = os.environ.get("ROOMS_QUOTA_HELPER", "").strip()

USER_IDLE = 180          #使用者講完話三分鐘內不插進那個對話
OWN_ECHO = 20             # 我們自己送進去的那一輪也會觸發 hook、更新 last_seen，這段時間內的不算使用者
AFTER_CHECK = 8           # 送出後幾秒回頭確認那一輪有沒有跑起來
CAP_PER_HOUR = 30         # 每個 agent 每小時最多被房間叫醒幾次
BACKOFF = {"unavailable": 600, "desktop_closed": 300, "race": 3, "error": 60, "detached": 60, "user_turn": 5}
DETACHED = "already has an active writer"
CLAUDE_HOME = os.path.expanduser(os.environ.get("ROOMS_CLAUDE_HOME", "~/.claude"))
CLAUDE_BIN = paths.find_bin("claude", "ROOMS_CLAUDE_BIN") or "claude"
# 重開 Claude 視窗的指令：{script} 換成要跑的 shell 腳本、{title} 換成視窗標題。沒設時在 WSL 用 Windows Terminal
# 開一個 WSL 分頁（發行版見 paths.wsl_distro）；不是 WSL 又沒設就不開，只記錄
CLAUDE_OPEN = os.environ.get("ROOMS_CLAUDE_OPEN", "").strip()
# ROOMS_CLAUDE_HOMES：房間可以在背景開 Claude 成員的帳號（CLAUDE_CONFIG_DIR），格式同 ROOMS_CODEX_HOMES；預設只有 ~/.claude
CLAUDE_NAMES = {}
for _entry in (os.environ.get("ROOMS_CLAUDE_HOMES", "").strip() or "~/.claude").split(":"):
    if _entry.strip():
        _name, _, _path = _entry.strip().rpartition("=")
        _path = os.path.expanduser(_path)
        CLAUDE_NAMES[_name or os.path.basename(_path)] = _path
CLAUDE_MEMBERS = os.path.expanduser("~/.local/state/agent-rooms/claude-members")


def refresh_accounts():
    """畫面上加的帳號（rooms/quota.py 的清單）併進來：spawn --account 用得到。只加不減，環境變數設的照舊在。"""
    try:
        from rooms import quota
        rows = quota.accounts()
    except Exception:
        return
    for r in rows:
        home = os.path.expanduser(r.get("home", ""))
        if r.get("kind") == "codex" and home and home not in NAMES:
            NAMES[home] = r["name"]
            ACCOUNTS.append(home)
        elif r.get("kind") == "claude" and home and r["name"] not in CLAUDE_NAMES:
            CLAUDE_NAMES[r["name"]] = home


refresh_accounts()
REOPEN_FRESH = 600        # 只為這段時間內真的有人找它（發言叫醒它）開視窗；進房、換主持這類事件和舊的積壓不算
SELF_RETRY = 300          # @自己 沒叫醒：每 5 分鐘再試
SELF_TRIES = 3            # 總共試幾次
REOPEN_GAP = 180          # 開過視窗後這段時間內不再開（等它起來、hook 接手）   # 視窗自己握著對話、沒接背景服務：daemon 確定沒收下


class Refused(RuntimeError):
    """房間明確不收（HTTP 4xx，例如判官擋下、權限不夠）：重送一樣會被拒，要告訴發的人。"""


def call(method, path, **params):
    params = {k: v for k, v in params.items() if v is not None}
    url = BASE + path
    data = None
    if method == "GET":
        url += "?" + urllib.parse.urlencode(params)
    else:
        data = json.dumps(params, ensure_ascii=False).encode("utf-8")
    req = remote.sign(urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"}))
    try:
        with urllib.request.urlopen(req, timeout=70) as resp:
            i18n.heard(resp.headers)
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        i18n.heard(error.headers)
        payload = json.loads(error.read().decode("utf-8"))
        if not payload.get("ok") and 400 <= error.code < 500:
            raise Refused(payload.get("error"))
    if not payload.get("ok"):
        raise RuntimeError(payload.get("error"))
    return payload["result"]


PERMS_CACHE = os.path.expanduser("~/.local/state/agent-rooms/edit-blocked.json")
_perms_lock = threading.Lock()


def edit_blocked(session):
    """這個對話坐的職位不允許改檔（常駐預設如此）：房間送進去的每一輪用唯讀沙盒、Claude 成員不給改檔工具。
    跟 hook 的 PreToolUse 是同一條規則，這裡是 hook 沒裝、或 Codex 沒有 PreToolUse 時的那一道。

    問不到核心時用最後一次查到的結果（存在檔案裡，轉送程式重開也還在）：已知受限的對話照樣唯讀，
    從沒查到過的照一般成員放行。全部擋會讓所有成員在核心重啟的空檔都變唯讀、做不了事；
    全部放行則常駐會在那個空檔拿到可寫的一輪。用快取只會在「核心斷線期間使用者剛好改了權限」時跟現況不一致，
    而那時偏嚴（剛開放改檔仍唯讀）或偏寬（剛關掉仍可寫）都只到核心接回、下一次查到為止。"""
    try:
        got = call("GET", "/api/perms", session=session)
    except Exception:
        with _perms_lock:
            return bool(_read_perms_cache().get(session))
    blocked = got.get("perms") is not None and not got["perms"].get("edit")
    with _perms_lock:
        known = _read_perms_cache()
        if known.get(session, False) != blocked:
            if blocked:
                known[session] = True
            else:
                known.pop(session, None)          # 只記受限的：一般成員不必記，檔案不會越長越大
            _write_perms_cache(known)
    return blocked


def _read_perms_cache():
    try:
        with open(PERMS_CACHE, encoding="utf-8") as fh:
            got = json.load(fh)
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_perms_cache(known):
    try:
        os.makedirs(os.path.dirname(PERMS_CACHE), exist_ok=True)
        tmp = PERMS_CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(known, fh)
        os.replace(tmp, PERMS_CACHE)
    except OSError as error:
        log(tr("記不下職位權限的快取"), error)


def log(*parts):
    print(datetime.datetime.now().strftime("%H:%M:%S"), *parts, flush=True)


def _found(root, thread_id):
    return bool(glob.glob(os.path.join(root, "*", "*", "*", f"*{thread_id}*.jsonl")))


def _sock(home):
    path = _sock_path(home)
    if not _listening(path):
        _start_daemon(home)
    return path


def _listening(path):
    """socket 有人在聽才算服務開著。只看檔案在不在不夠：WSL 重開後 /tmp 裡上一次的 socket 檔還留著，
    服務已經死了，連過去是 Connection refused，又因為檔案在而不會去開新的（2027-01-01 剪片二一直送不到）。"""
    import socket
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(1)
    try:
        s.connect(path)
        return True
    except OSError:
        return False
    finally:
        s.close()


def _sock_path(home):
    return os.path.join(home, "app-server-control", "app-server-control.sock")


def _running_sock(home):
    """這個帳號的背景服務開著就回 socket，沒開回 None。只是問問題時用：沒開的服務不可能掛著任何對話，
    不必為了問一句把它叫起來（2026-12-09：沒在用的帳號被這樣叫起來，白佔記憶體）。"""
    path = _sock_path(home)
    return path if _listening(path) else None


_daemon_tried = {}
_daemon_lock = threading.Lock()


def _start_daemon(home):
    """背景服務的 socket 在 /tmp，電腦重開就沒了；沒人開過 codex 之前誰都送不進去。看到不在就替那個帳號開起來（一分鐘最多試一次）。"""
    with _daemon_lock:
        if time.time() - _daemon_tried.get(home, 0) < 60:
            return
        _daemon_tried[home] = time.time()
    try:
        # 先用那個帳號自己裝好的 codex（原生執行檔，不靠 node／PATH）；沒有才找 PATH 上的
        exe = paths.codex_bin(home)
        out = subprocess.run([exe, "app-server", "daemon", "start"], env=dict(os.environ, CODEX_HOME=home),
                             capture_output=True, text=True, timeout=90)
        log(account_name(home), tr("背景服務不在，開起來了") if out.returncode == 0 else tr("背景服務開不起來"),
            (out.stdout or out.stderr).strip().splitlines()[-1:] if (out.stdout or out.stderr) else "")
    except Exception as error:
        log(account_name(home), tr("背景服務開不起來"), error)


def _has_quota(home):
    """這個帳號現在還能跑嗎？查不到就當可以（讓 daemon 自己回錯）。"""
    try:
        if QUOTA_HELPER:
            if QUOTA_HELPER not in sys.path:
                sys.path.append(QUOTA_HELPER)
            import codexquota
            info = codexquota.read(home)
        else:
            from rooms import quota         # 沒有另外的額度工具：用房間自己的（畫面左邊額度欄同一份）
            info = quota.usage({"kind": "codex", "home": home})
    except Exception:
        return True
    if info.get("error"):
        return True
    return all(((w or {}).get("used") or 0) < 100 for w in (info.get("five_hours"), info.get("week")))


CODEX_HOMES = os.path.expanduser("~/.local/state/agent-rooms/codex-homes")


def _seen_home(thread_id, home=None):
    """這個對話上次是在哪個帳號的背景服務裡活著（有視窗開著、或正在跑）。給 home 就記下來。
    兩個帳號的 sessions 資料夾是同一份，任何一個服務都載得到它；不記住的話，當下問不到時會被
    載進另一個帳號，變成兩個服務各跑一份（2026-12-15：視窗在第二個帳號，轉送程式卻從第一個帳號開了一輪）。"""
    path = os.path.join(CODEX_HOMES, thread_id)
    if home:
        os.makedirs(CODEX_HOMES, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(home)
        return home
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip() or None
    except OSError:
        return None


def locate(thread_id):
    """這個 Codex 對話要怎麼送：回 (種類, socket 或 None, 說明)。找不到回 None。

    桌面版 → 桌面轉接器。WSL 的對話 → 先找哪個帳號的 daemon 已經掛著它（有視窗開著就是那個），
    都沒掛就挑還有額度的帳號；每個帳號都沒額度回 ("cli", None, 原因)。
    """
    if _found(DESKTOP_SESSIONS, thread_id):
        return "desktop", None, tr("桌面版")
    # 先問 daemon：剛開、還沒跑過第一輪的對話還沒有紀錄檔。房間開的成員只問它指定的帳號，
    # 免得之前被錯誤載入到別的帳號後，就一直留在那個帳號跑
    member_home = codex_member(thread_id).get("home")
    seen = _seen_home(thread_id)
    for home in ([member_home] if member_home in ACCOUNTS else ACCOUNTS):
        sock = _running_sock(home)
        if not sock:
            continue
        state, error = adapter("cli", sock, {"method": "thread/state", "params": {"threadId": thread_id}})
        if not error and (state.get("threadRuntimeStatus") or {}).get("type") in ("idle", "active"):
            _seen_home(thread_id, home)
            return "cli", sock, tr("{0}（對話掛在這個帳號）", account_name(home))
    if seen in ACCOUNTS and member_home not in ACCOUNTS and _running_sock(seen):
        # 上次在這個帳號活著、這次沒問到：留在原帳號，不換到別的帳號去載它
        return "cli", _sock(seen), tr("{0}（上次在這個帳號）", account_name(seen))
    if not _found(WSL_SESSIONS, thread_id):
        return None
    # 房間開的成員開在哪個帳號就一直用那個：spawn 指定帳號常是為了額度分配（例如某帳號的額度另有用途），
    # 叫回來時換帳號等於違反指定（2026-12-07：第二個 Codex 帳號開的成員被 room on 叫回來，跑到 ~/.codex）
    home = member_home
    if home in ACCOUNTS:
        if _has_quota(home):
            return "cli", _sock(home), tr("{0}（開成員時指定的帳號）", account_name(home))
        return "cli", None, tr("{0} 的額度用完了（開成員時指定這個帳號，不換）", account_name(home))
    for home in ACCOUNTS:
        if _has_quota(home):
            return "cli", _sock(home), tr("{0}（還有額度）", account_name(home))
    return "cli", None, tr("每個 Codex 帳號的額度都用完了")


def account_name(home):
    return NAMES.get(home, os.path.basename(home))


CODEX_MEMBERS = os.path.expanduser("~/.local/state/agent-rooms/codex-members")


def codex_member(thread_id):
    """房間開的 Codex 成員指定的模型、推理強度（沒指定就照帳號的 config.toml）。"""
    try:
        with open(os.path.join(CODEX_MEMBERS, thread_id + ".json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def check_model(home, model, effort):
    """先問那個帳號有沒有這個模型、支不支援這個推理強度，錯了在開對話前就說。"""
    got, error = adapter("cli", _sock(home), {"method": "model/list", "params": {}})
    if error:
        raise RuntimeError(tr("{0} 查不到可用的模型：{1}", account_name(home), error))
    models = {m.get("model") or m.get("id"): m for m in got.get("data", [])}
    name = model or next((k for k, m in models.items() if m.get("isDefault")), None)
    if model and model not in models:
        raise RuntimeError(tr("{0} 沒有 {1}（有：{2}）", account_name(home), model, tr('、').join(models)))
    efforts = [e.get("reasoningEffort") for e in (models.get(name) or {}).get("supportedReasoningEfforts", [])]
    if effort and efforts and effort not in efforts:
        raise RuntimeError(tr("{0} 不支援推理 {1}（可以：{2}）", name, effort, tr('、').join(efforts)))


def spawn(cwd, account=None, model=None, effort=None):
    """在背景服務開一個新的 Codex 對話（沒有視窗）。

    account 指定帳號（名字）就只用那個；沒指定就照 ROOMS_SPAWN_ACCOUNTS 的順序挑還有額度的。
    回 (thread id, 帳號資料夾)；開不成丟 RuntimeError。model／effort 指定了就只套在這個成員（開對話與之後每一輪），
    不改帳號的 config.toml；沒指定照帳號設定。核准改成 never：沒有視窗就沒人能按核准，要核准的指令直接失敗、不會卡住。
    """
    refresh_accounts()
    by_name = {account_name(h): h for h in ACCOUNTS}
    if account:
        if account not in by_name:
            raise RuntimeError(tr("沒有這個 Codex 帳號：{0}（有：{1}）", account, tr('、').join(by_name)))
        homes = [by_name[account]]
    else:
        order = [by_name[n] for n in SPAWN_ORDER if n in by_name]
        homes = [h for h in order + [h for h in ACCOUNTS if h not in order] if _has_quota(h)]
        if not homes:
            raise RuntimeError(tr("Codex 帳號的額度都用完了"))
    errors = []
    for home in homes:
        if model or effort:
            try:
                check_model(home, model, effort)
            except RuntimeError as bad:
                errors.append(str(bad))
                continue
        got, error = adapter("cli", _sock(home), {"method": "thread/start", "params": dict(cwd=cwd, **({"model": model} if model else {}))})
        if not error:
            # 每個成員都記下開在哪個帳號（畫面上算每個帳號有幾個在跑）；model／effort 指定了也一起記
            os.makedirs(CODEX_MEMBERS, exist_ok=True)
            with open(os.path.join(CODEX_MEMBERS, got["threadId"] + ".json"), "w", encoding="utf-8") as fh:
                json.dump({"model": model, "effort": effort, "account": account_name(home), "home": home}, fh)
            return got["threadId"], home
        errors.append(tr("{0}：{1}", account_name(home), error))
    raise RuntimeError(tr("開不了新的 Codex 對話：") + tr("；").join(errors))


def window_holder(thread_id):
    """背景服務沒載入這個對話時，還有沒有程式開著它的紀錄檔（＝沒接上服務、自己獨立跑的視窗）。

    有的話回那個視窗的 CODEX_HOME（看它屬於哪個帳號），沒有回 None。
    """
    from rooms import windows
    for pid in procs.holding(thread_id):
        args = procs.args(pid) or [""]
        if "app-server-daemon" in (procs.exe(pid) or "") and (os.path.basename(args[0]) != "codex" or windows.codex_service(args)):
            continue                        # 背景服務自己開著的不算視窗（房間開的視窗跟它用同一個執行檔，要看子指令）
        env = procs.environ(pid) or {}      # macOS 讀不到別的程式的環境變數：當作預設帳號
        return env.get("CODEX_HOME", "~/.codex")
    return None


def window_open(thread_id):
    return window_holder(thread_id) is not None


def resume_hint(thread_id, home):
    """重開那個對話的指令；不是預設帳號就帶上 CODEX_HOME。"""
    home = (home or "~/.codex").replace(os.path.expanduser("~"), "~")
    prefix = "" if home in ("~/.codex", "") else f"CODEX_HOME={home} "
    return f"`{prefix}codex resume {thread_id}`"


def adapter(kind, sock, request):
    env = dict(os.environ)
    if sock:
        env["CODEX_CLI_SOCKET"] = sock
    exe = DESKTOP if kind == "desktop" else CLI
    proc = subprocess.run([exe, "rpc"], input=json.dumps(request, ensure_ascii=False), text=True,
                          capture_output=True, env=env, timeout=90)
    try:
        out = json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        return None, tr("轉接器沒有回 JSON（exit {0}）：{1}", proc.returncode, proc.stderr.strip()[:200])
    if "error" in out:
        return None, out["error"].get("message", "")
    return out.get("result"), None


def last_seen(session):
    """使用者最後一次在這個對話講話的時間（acc 的 last_seen，每次 UserPromptSubmit 都會更新）。"""
    try:
        with open(os.path.join(ACC_SESSIONS, session + ".json"), encoding="utf-8") as fh:
            return datetime.datetime.fromisoformat(json.load(fh)["last_seen"]).timestamp()
    except Exception:
        return 0


def user_active(session, last_sent):
    """使用者剛在這個對話講過話嗎？回還剩幾秒（0 是沒有）。"""
    seen = last_seen(session)
    if not seen:
        return 0
    if last_sent and abs(seen - last_sent) < OWN_ECHO:
        return 0                                  # 那是我們送進去的那一輪
    left = USER_IDLE - (time.time() - seen)
    return max(0, left)


def render(room, session, events):
    """送進 Codex 的內容：房間規則（它沒有房間 hook）＋這一批訊息。"""
    from rooms.cli import contact_lines, notice_lines
    overview = call("GET", "/api/overview", **{"as": session})
    notices = notice_lines(overview) + contact_lines(overview, session, codex=True)
    if is_dm(events):
        return render_dm(events, notices)
    from rooms.cli import CODEX_RULES as RULES, codex_global_rules, commit_line, line_for, maintainer_line, room_names, scope_line, tools_text
    me = next((m for m in room["members"] if m["session"] == session), {"name": session[:8]})
    rules = tr(RULES).format(user=USER_NAME, user_id=USER, owner_label=owner_label(), room=room["name"], room_id=room["room_id"], name=me["name"], owner=room["owner_name"],
                         session=session, room_cmd=os.path.join(ROOT, "bin", "room"),
                         commit_line=commit_line(session, codex=True),
                         maintainer_line=maintainer_line(overview), scope_line=scope_line(overview, session, room, codex=True))
    g = (overview.get("globals") or {}).get(session)
    if g:
        kind = g["kind"]
        rules += "\n" + codex_global_rules(kind, (overview.get("role_titles") or {}).get(kind, kind),
                                            (overview.get("role_perms") or {}).get(kind))
    tools = tools_text(overview, [room["room_id"]])
    projects = room_projects(room["room_id"], session, codex=True)
    names = room_names(overview, room)
    lines = [line_for(e, names, session, here=room["room_id"], codex=True) for e in events]
    # 開頭標 REOPEN_MARK：Codex 的 UserPromptSubmit hook 也會看到這一輪，標了才不會被記成使用者開口（原話查核靠那份紀錄）
    return (tr(REOPEN_MARK) + rules + "".join(f"\n\n{line}" for line in notices)
            + (f"\n\n{tools}" if tools else "") + (f"\n\n{projects}" if projects else "")
            + tr("\n\n房間的新訊息：\n") + "\n".join(lines))


def batch_of(got):
    """這一次要送哪些：(房號, 事件)。有使用者的私訊就先單獨送私訊（自己一輪或插進正在跑的那一輪），房間的留到下一圈。"""
    from rooms.cli import dm_first
    events = dm_first(got["events"])
    return (events[0]["room_id"] if events and events[0].get("dm") else got["room_id"]), events


def last_seqs(events, room_id=None):
    """這一批在每間房各送到第幾則。一批可能跨房（主持人暫時在別間，他負責的那間叫他的也在裡面），編號是各房自己數的：
    已讀要記在訊息所在的那間，記到別間會一直重送，還會把那間沒送過的跳過去。"""
    last = {}
    for e in events:
        rid = e.get("room_id") or room_id
        last[rid] = max(last.get(rid, 0), e["seq"])
    return last


def is_dm(events):
    return bool(events) and bool(events[0].get("dm"))


def render_dm(events, notices=()):
    """使用者的私訊：只附主持的有效公告，不附房間規則。開頭標 REOPEN_MARK：hook 看得出是房間送進去的。"""
    from rooms.cli import line_for
    return tr(REOPEN_MARK) + "\n".join([*notices, *(line_for(e, "") for e in events)])


def room_projects(room_id, session, codex=False):
    """這間房相關的專案（看板上 rooms 含這間的卡）；拿不到看板就不附，不擋住送訊息。"""
    from rooms.cli import room_plan_text
    try:
        return room_plan_text(call("GET", "/api/plan", **{"as": session}), room_id, codex)
    except Exception as error:
        log(session, tr("讀不到看板"), error)
        return ""


class Worker(threading.Thread):
    def __init__(self, session):
        super().__init__(daemon=True)
        self.session = session
        self.sent = []            # 最近一小時送出的時間
        self.last_sent = 0
        self.stop = False
        self.reported = None      # 這一批送不到已經通知過了（重試時不再洗版）
        self.headless = None      # 負責人或使用者要他沒開視窗也做事（room on／room spawn）
        self.held = None          # 這一批已經記過「等使用者那一輪」了
        self.wait_turn = False    # 成員設了「做事中先不打擾」：正在跑時不 turn/steer
        self.now = False          # 使用者按了「立刻送」：不等它手上那一輪
        self.typed = None         # 已經從輸入外殼叫過的那一批（每間房各到第幾則）
        self.idle_since = None    # 視窗閒著、私訊沒有 hook 收，從什麼時候開始的
        self.user_seen = last_seen(session)   # 已經回報過的使用者最後一次在這個對話講話的時間

    def note(self, action, detail, light=False, notify=(), rooms=()):
        log(self.session, action, detail)
        try:
            call("POST", "/api/delivery", session=self.session, action=action, detail=detail, light=light,
                 notify=list(notify), rooms=list(rooms))
        except Exception as error:
            log(tr("記錄失敗"), error)

    def hold(self, seconds):
        """等一陣子再試；使用者這時按了「立刻送」就馬上回來。"""
        left = seconds
        while left > 0 and not self.stop:
            began, wait = time.time(), min(left, 30)
            try:
                if call("GET", "/api/listen", session=self.session, wait=wait, triggers_only=1, now_only=1,
                        consume=0, heartbeat=0).get("now"):
                    return
            except Exception:
                pass
            if time.time() - began < wait * 0.9:       # 核心沒等就回來（連不上、舊版）：自己等，別空轉
                time.sleep(wait)
            left -= wait

    def not_now(self, why):
        """使用者按了「立刻送」但送不了：把原因交給畫面，不讓他空等。"""
        self.now = False
        log(self.session, tr("立刻送不了"), why)
        try:
            call("POST", "/api/not_now", session=self.session, why=why)
        except Exception as error:
            log(tr("記錄失敗"), error)

    def not_typed_why(self, why):
        """輸入外殼不肯送的代號 → 給使用者看的原因。"""
        return {
            "typing": tr("{0} 正在那個視窗打字，先不插進去", USER_NAME),
            "draft": tr("那個視窗的輸入框裡有打到一半的字，不能插進去；送出或清掉之後才能送"),
            "no_box": tr("那個視窗現在沒有輸入框（可能停在權限詢問或選單），要先到視窗處理"),
        }.get(why) or tr("那個視窗的輸入外殼沒有回應；訊息留著，照平常的時機送")

    def window_poll(self, got):
        """視窗開著、訊息還在等：隔幾秒再看一次。有私訊、又打得進去的看勤一點，Esc 之後才不用等很久。"""
        return 1 if is_dm(batch_of(got)[1]) and self.session in shell_windows() else 15

    def type_in(self, got):
        """視窗開著，該由房間打進去的就從輸入外殼打（等於使用者在視窗裡打字，正在跑的指令會移到背景）。回有沒有送。
        兩種情況才打，其他照舊由視窗自己的 hook 收：
          - 使用者按了「立刻送」
          - 有他的私訊在等，視窗閒著、又沒有 hook 在等：他按 Esc 打斷時 Stop hook 不會觸發，沒有人來收
          - 房間訊息在等，視窗閒著、沒有 hook 在等，而且上一輪是 API 出錯結束的（連不上、伺服器錯誤）：
            那不是使用者把它停下來，是一輪被網路打斷、Stop hook 沒跑，房間該照常叫醒它（2026-12-30）
        房間訊息平常不打：使用者按 Esc 把它停下來時，不能因為別的成員說話又讓它跑起來。"""
        self.now = bool(got.get("now"))
        room_id, events = batch_of(got)
        idle = window_status(self.session) not in (None, "busy")
        if not self.now:
            if not (is_dm(events) or ended_on_api_error(self.session)) or not idle or hook_waiting(self.session):
                self.idle_since = None
                return False
            self.idle_since = self.idle_since or time.time()
            if time.time() - self.idle_since < SHELL_GRACE:
                return False
        elif idle and hook_waiting(self.session):
            time.sleep(SHELL_GRACE)             # 閒著、hook 也在等：它自己馬上會收，兩邊都送會收到兩次
            got = call("GET", "/api/listen", session=self.session, wait=0, triggers_only=1, now_only=1, consume=0, heartbeat=0)
            if not got.get("now"):
                return True
            room_id, events = batch_of(got)
        pid = shell_windows().get(self.session)
        state = ptyshell.ask(pid, {"op": "state"}, timeout=3) if pid else None
        why = state.get("why", "") if state else "gone"
        if why:
            if self.now:
                self.not_now(self.not_typed_why(why))
            elif pid and self.held != ("shell", events[-1]["seq"]):
                self.held = ("shell", events[-1]["seq"])
                self.note("delayed", tr("私訊還沒打進視窗：{0}", self.not_typed_why(why)))
            return False
        # 只打一句短的，訊息由它的 UserPromptSubmit hook 附上、附了才算送到（跟重開視窗的 REOPEN_PROMPT 一樣）。
        # 不打全文：好幾行的貼上會被 Claude Code 標成別處貼來的內容，它不照做（見 ptyshell.TEXT_MAX）
        batch = last_seqs(events, room_id)
        if self.typed == batch:                 # 這一批叫過了，它的 hook 沒來收：再打也一樣，不一直打
            if self.now:
                self.not_now(tr("已經在那個視窗裡叫它了，但它的 hook 沒有來收；訊息留著，照平常的時機送"))
            return False
        what = tr("{0} 的私訊附在下面，照平常處理。", USER_NAME) if is_dm(events) else tr("房間的新訊息附在下面，照平常處理。")
        from rooms.cli import mark_woke
        mark_woke(self.session)                 # 這一句也會更新 acc 的 last_seen：記下來，才不會當成使用者在打字
        reply = ptyshell.ask(pid, {"op": "send", "text": tr(REOPEN_MARK) + what})
        if reply and not reply.get("ok") and not reply.get("sent"):
            if self.now:                        # 看完到送出之間他剛好開始打字
                self.not_now(self.not_typed_why(reply.get("why")))
            return False
        self.typed, self.idle_since = batch, None
        if not reply or not reply.get("ok"):
            self.fail("uncertain", tr("從輸入外殼打進視窗後，沒看到它送出去；請看那個視窗的輸入框有沒有留著「{0}」", what), events)
            return True
        deadline = time.time() + 6              # hook 最多跑 4 秒多
        while time.time() < deadline:
            left = call("GET", "/api/listen", session=self.session, wait=0, triggers_only=1, consume=0, heartbeat=0)["events"]
            if not any(e["seq"] <= batch.get(e.get("room_id") or room_id, 0) for e in left):
                self.reported = None
                self.note("typed", tr("從輸入外殼打進視窗：{0} 則（到 #{1}）", len(events), events[-1]["seq"]))
                self.now = False
                return True
            time.sleep(0.3)
        return False                            # 下一圈照上面「叫過了」處理

    def copy_ready(self, events):
        """開在獨立副本的成員：副本合回去清掉後又被叫醒，先在原本的位置重開一份。開不回來就講原因、訊息留著，回 False。"""
        try:
            worktree.ready(self.session)
            return True
        except (RuntimeError, OSError) as error:
            self.fail("no_copy", tr("它的獨立副本開不回來，訊息留著：{0}", error), events)
            time.sleep(BACKOFF["unavailable"])
            return False

    def fail(self, action, detail, events):
        """送不到：亮燈，並在房裡告訴找他的人。同一批只通知一次，之後重試只記紀錄。"""
        if self.now:
            self.not_now(detail)
        key = (action, events[-1]["seq"])
        if self.reported == key:
            log(self.session, action, tr("（已通知過）"), detail)
            return
        self.reported = key
        senders, rooms = [], []
        for e in events:
            if self.session in e.get("wake", ()):
                if e["from"] not in senders:
                    senders.append(e["from"])
                if e.get("room_id") and e["room_id"] not in rooms:
                    rooms.append(e["room_id"])        # 送不到記在找他的訊息所在的房（負責人人在別間時不是同一間）
        self.note(action, detail, light=True, notify=senders, rooms=rooms)

    def run(self):
        held = None
        while not self.stop:
            try:
                self.check_user()
                got = call("GET", "/api/listen", session=self.session, wait=30, triggers_only=1,
                           consume=0, heartbeat=0, **self.letters())
                if got.get("letter"):
                    self.read_letter()
                    continue
                off = got.get("off")
                if off and last_seen(self.session) > off["at"] + OWN_ECHO:
                    #使用者回到這個對話打字了：標回線上，留著的訊息下一圈就補送
                    call("POST", "/api/off", session=self.session, on=0, **{"as": self.session})
                    self.note("online", tr("使用者回到這個對話了，標回線上，補送留著的訊息"))
                    continue
                if not got["events"]:
                    continue
                room_id, events = batch_of(got)
                self.headless = got.get("headless")
                self.wait_turn = bool(got.get("wait_turn"))
                self.now = bool(got.get("now"))
                self.sent = [t for t in self.sent if time.time() - t < 3600]
                if len(self.sent) >= CAP_PER_HOUR and not is_dm(events) and not self.now:      # 使用者自己打的字、自己按的不受次數限制
                    if held != ("cap", events[-1]["seq"]):
                        self.note("capped", tr("一小時內已叫醒 {0} 次，先停；訊息留著", CAP_PER_HOUR), light=True)
                        held = ("cap", events[-1]["seq"])
                    self.hold(60)
                    continue
                if not self.stop:               # 剛離開房間就不送了
                    self.deliver(room_id, events)
            except Exception as error:
                log(self.session, tr("錯誤"), error)
                time.sleep(BACKOFF["error"])

    def letters(self):
        """能不能收朋友的信：開著（房間開的成員不用視窗）、閒著，而且這一輪擋得住工具。Codex 用唯讀沙盒擋寫檔；
        沙盒管不到它另外接的 MCP 工具，接了又沒有 PreToolUse hook 就不收，把原因給使用者看。"""
        if not wants_letters(self.session):
            return {}
        member = codex_member(self.session)
        if not member and not window_open(self.session) or codex_turn_running(self.session):
            return {}
        extra = codex_other_tools(member.get("home") or _seen_home(self.session))
        if extra:
            call("POST", "/api/letters/blocked", session=self.session,
                 why=tr("這個 Codex 帳號另外接了工具（{0}），讀信那一輪擋不住", tr("、").join(extra)))
            return {}
        return {"letters": 1}

    def read_letter(self):
        """朋友的信自己一輪、唯讀沙盒。原本的沙盒先記下來，使用者之後說話時還給它。"""
        where = locate(self.session)
        kind, sock, _ = where or ("", None, "")
        state, error = adapter("cli", sock, {"method": "thread/state", "params": {"threadId": self.session}}) if kind == "cli" and sock else ({}, "closed")
        status = (state.get("threadRuntimeStatus") or {}).get("type") if not error else ""
        ready = status == "idle" or status == "notLoaded" and bool(codex_member(self.session))
        policy = codex_last_policy(self.session).get("sandboxPolicy") if ready else None
        if policy and (policy["type"] != "readOnly" or not letter_sandbox(self.session)):      # 唯讀可能是上一封信留下的
            letter_sandbox(self.session, policy)
        letter = call("POST", "/api/letters/take", session=self.session, busy=not ready)
        if not letter:
            time.sleep(2)
            return
        chosen = codex_member(self.session)
        result, error = adapter("cli", sock, {"method": "turn/start", "params": {
            "threadId": self.session, "input": [{"type": "text", "text": letter["text"]}], "sandbox": "read-only",
            **{k: v for k, v in chosen.items() if v and k in ("model", "effort")}}})
        turn = ((result or {}).get("turn") or {}).get("id") or ""
        self.last_sent = time.time()
        if error or not turn:
            call("POST", "/api/dm/answer", session=self.session, text="", why=tr("這封信沒有送進 Codex：{0}", error or tr("沒有回應")))
            return
        call("POST", "/api/letters/started", session=self.session, turn=turn)
        self.note("letter", tr("朋友的信送進去了，等它轉述"))

    def confirm_closed(self, wait=10):
        """看起來沒載入（notLoaded）時，隔一下再問一次：剛好在換輪、服務剛重啟時會短暫問不到，
        一次就標下線會誤判（2026-12-15 編曲：交件後立刻被標「視窗關了」）。兩次都沒載入才算關了。"""
        time.sleep(wait)
        where = locate(self.session)
        if not where or where[0] != "cli" or not where[1]:
            return True
        state, error = adapter("cli", where[1], {"method": "thread/state", "params": {"threadId": self.session}})
        return not error and (state.get("threadRuntimeStatus") or {}).get("type") == "notLoaded" \
            and not window_open(self.session)

    def check_user(self):
        """使用者在這個 Codex 對話裡講話了（不是我們送進去的那一輪）：告訴核心他在場，互相 @ 的計數歸零。"""
        seen = last_seen(self.session)
        if seen > self.user_seen and not (self.last_sent and abs(seen - self.last_sent) < OWN_ECHO):
            got = call("POST", "/api/user_here", session=self.session)
            if got.get("resumed"):
                self.note("resumed", tr("使用者在這個對話講話了，房間解除暫停"))
        self.user_seen = max(self.user_seen, seen)

    def deliver(self, room_id, events):
        from rooms import windows
        where = locate(self.session)
        if where is None:
            self.fail("not_found", tr("找不到這個 Codex 對話的紀錄（不是 Codex，或還沒開始過）"), events)
            self.hold(BACKOFF["unavailable"])
            return
        kind, sock, why = where
        if kind == "cli" and sock is None:
            self.fail("unavailable", why + tr("；訊息留著，之後會再試"), events)
            self.hold(BACKOFF["unavailable"])
            return
        state, error = adapter(kind, sock, {"method": "thread/state", "params": {"threadId": self.session}})
        if error:
            reason = "desktop_closed" if kind == "desktop" else "unavailable"
            self.fail(reason, tr("問不到對話狀態：{0}；訊息留著，之後會再試", error), events)
            self.hold(BACKOFF[reason])
            return
        call("POST", "/api/touch", session=self.session)
        status = (state.get("threadRuntimeStatus") or {}).get("type")
        if status == "active" and not self.now and user_active(self.session, self.last_sent):
            # 正在跑的是使用者剛開的那一輪：不插進去，等它跑完（閒下來）馬上送
            if self.held != events[-1]["seq"]:
                self.note("delayed", tr("使用者正在跟它講話，等那一輪跑完再送"))
                self.held = events[-1]["seq"]
            self.hold(BACKOFF["user_turn"])
            return
        blocked = edit_blocked(self.session)
        if blocked and kind == "desktop":
            # 桌面版走桌面程式內部的 IPC（沒有公開文件、隨版本改），送出的沙盒設定有沒有生效房間確認不了；
            # 確認不了就不送，訊息留著，免得受限的職位拿到一輪可以寫檔的
            self.fail("readonly_unavailable", tr("這個對話的職位不允許改檔，但它開在 Codex 桌面版，房間送進去的那一輪沒辦法設成唯讀，"
                      "所以不替它送；訊息留著。改用 CLI 開這個對話（codex resume），或由使用者在職位的「權限」打開改檔"), events)
            self.hold(BACKOFF["unavailable"])
            return
        if status == "active" and blocked:
            # 插話（turn/steer）只是把訊息加進正在跑的那一輪，沙盒沿用那一輪的；那一輪可能是使用者在視窗裡開的、可以寫檔。
            # 等它跑完，用新的一輪（turn/start 帶唯讀）送進去
            if self.now:
                self.not_now(tr("職位不允許改檔：不插進正在跑的那一輪，等它跑完用唯讀的新一輪送"))
            if self.held != ("readonly", events[-1]["seq"]):
                self.note("delayed", tr("職位不允許改檔：不插進正在跑的那一輪，等它跑完用唯讀的新一輪送"))
                self.held = ("readonly", events[-1]["seq"])
            self.hold(BACKOFF["user_turn"])
            return
        if status == "active" and self.wait_turn and not self.now:
            # 成員設了「做事中先不打擾」：不插話（turn/steer），等它跑完用新的一輪（turn/start）送
            if self.held != ("wait_turn", events[-1]["seq"]):
                self.note("delayed", tr("這個成員設了做事中先不打擾：不插進正在跑的那一輪，等它跑完再送"))
                self.held = ("wait_turn", events[-1]["seq"])
            self.hold(BACKOFF["user_turn"])
            return
        if status == "active":
            method = "turn/steer"
        elif status == "idle":
            method = "turn/start"
        elif status == "notLoaded" and kind == "cli" and window_open(self.session):
            self.fail("detached", tr("那個 Codex 視窗沒接上房間（帶了 -c 這類參數開的視窗會自己獨立跑），訊息留著；"
                      "關掉那個視窗、用 {0} 重開後會自動補送", resume_hint(self.session, window_holder(self.session))), events)
            self.hold(BACKOFF["detached"])
            return
        elif status == "notLoaded" and kind == "cli" and is_dm(events) and window_coming(self.session):
            if self.now:
                self.not_now(tr("正在開它的視窗，開好就送進去"))
            self.hold(BACKOFF["user_turn"])
            return
        elif status == "notLoaded" and kind == "cli" and (self.headless or is_dm(events)):
            method = "turn/start"            # 轉接器會先在背景載入（thread/resume）再送
            why += tr("，背景載入（") + (tr("私訊") if not self.headless else tr("房間開的") if self.headless.get("spawned")
                                    else tr("被叫回來的")) + tr("）")
        elif status == "notLoaded" and not self.confirm_closed():
            return
        elif status == "notLoaded":
            # 視窗關了：使用者關掉就是不要它跑。標下線、訊息留著，他回到那個對話打字時才補送
            call("POST", "/api/off", session=self.session, on=1, reason=tr("視窗關了"), **{"as": self.session})
            self.note("offline", tr("視窗關了，標成下線；{0} 則訊息留著，使用者回到那個對話打字時補送", len(events)))
            return
        else:
            self.fail("unavailable", tr("對話狀態是 {0}（可能是額度用完），訊息留著，之後會再試", status), events)
            self.hold(BACKOFF["unavailable"])
            return
        if not self.copy_ready(events):
            return
        room = call("GET", f"/api/rooms/{room_id}", **{"as": self.session})
        text = render(room, self.session, events)
        params = {"threadId": self.session, "input": [{"type": "text", "text": text}]}
        if kind == "cli" and method == "turn/start" and ((self.headless or {}).get("spawned") or codex_member(self.session)):
            # 房間開的成員跟 Claude 成員一樣能寫使用者能寫的地方（2026-12-21：workspace-write 只開工作資料夾和 /tmp，
            # 派去剪片的成員寫不進影片資料夾）。被 room on 叫回來時 daemon 重新載入對話、不帶就退回唯讀，所以每次 turn/start 都帶
            params["sandbox"] = "danger-full-access"
        elif method == "turn/start" and kind == "cli" and is_dm(events) and not blocked \
                and (status == "notLoaded" or not windows.codex_watched(self.session)):
            # 他自己開的對話、沒有視窗：照它上一輪在視窗裡的沙盒。視窗關掉後背景服務還會留著它一分鐘（狀態是 idle），也算沒有視窗
            params.update(codex_last_policy(self.session))
        if kind == "cli" and method == "turn/start" and blocked:
            params["sandbox"] = "read-only"        # 職位不准改檔：這一輪起唯讀（房間的事走 MCP 工具，不受沙盒影響）
        if kind == "cli" and method == "turn/start":
            chosen = codex_member(self.session)       # 開成員時指定的模型／推理強度，每一輪都帶上
            params.update({k: v for k, v in chosen.items() if v and k in ("model", "effort")})
        if method == "turn/start" and "sandbox" not in params and (saved := letter_sandbox(self.session)) \
                and codex_last_policy(self.session).get("sandboxPolicy", {}).get("type") == "readOnly":
            params["sandboxPolicy"] = saved         # 讀朋友來信那一輪改成了唯讀，Codex 會一直沿用：還給它原本的
        result, error = adapter(kind, sock, {"method": method, "params": params})
        if error and ("No message sent" in error or THREAD_CLOSING in error):
            # 「is closing」是背景服務正在卸下這個對話（上一輪剛跑完）時明確拒收，訊息沒有進去：等它卸完再送，不算結果不確定
            log(self.session, tr("狀態剛好變了，重試"), error)
            time.sleep(BACKOFF["race"])
            return
        if error and DETACHED in error:
            self.fail("detached", tr("那個 Codex 視窗沒接上房間（帶了 -c 這類參數開的視窗會自己獨立跑），訊息留著；"
                      "關掉那個視窗、用 {0} 重開後會自動補送", resume_hint(self.session, window_holder(self.session))), events)
            self.hold(BACKOFF["detached"])
            return
        if method == "turn/start":
            letter_sandbox(self.session, clear=True)
        # 送出去了，或結果不確定：都推進游標，不自動重送
        turn = result if isinstance(result, dict) else {}
        turn = (turn.get("turn") or {}).get("id") or turn.get("turnId") or ""      # turn/start、turn/steer 的回應欄位不同
        for rid, seq in last_seqs(events, room_id).items():
            call("POST", "/api/ack", session=self.session, room_id=rid, seq=seq, turn=turn)
        self.last_sent = time.time()
        self.sent.append(self.last_sent)
        if error:
            self.fail("uncertain", tr("{0} 送出後結果不確定（不會自動重送），請看那個對話有沒有收到：{1}", method, error), events)
            return
        self.reported = None
        self.note(method.split("/")[1], tr("{0} 送了 {1} 則（到 #{2}）", why, len(events), events[-1]['seq']))
        # 送進去不等於跑得起來（例如額度用完會在幾秒內失敗）：回頭看一眼
        time.sleep(AFTER_CHECK)
        after, error = adapter(kind, sock, {"method": "thread/state", "params": {"threadId": self.session}})
        status = None if error else (after.get("threadRuntimeStatus") or {}).get("type")
        if status == "systemError":
            self.fail("failed_after", tr("訊息送進去了，但那一輪沒跑起來（對話變成錯誤狀態，常見是額度用完）"), events)


def codex_rollout(thread_id):
    """這個 Codex 對話的紀錄檔（各帳號、桌面版都找，拿最近寫過的）；找不到回 None。"""
    roots = {WSL_SESSIONS, DESKTOP_SESSIONS} | {os.path.join(h, "sessions") for h in ACCOUNTS}
    files = {os.path.realpath(f) for r in roots for f in glob.glob(os.path.join(r, "*", "*", "*", f"*{thread_id}*.jsonl"))}
    return max(files, key=os.path.getmtime) if files else None


def codex_last_policy(thread_id):
    """使用者自己開的 Codex 對話在背景跑一輪時要帶的沙盒：照它上一輪的（紀錄檔最後一個 turn_context），不放寬也不收緊。
    不帶的話，背景服務重新載入對話會退回帳號設定，常常變成唯讀（2026-12-27 實測）。讀不到就不帶。
    核准的設定不動：背景服務會記住這一輪用的，改成 never 的話，他之後開視窗也不會再看到核准詢問。見 codex_approvals。"""
    names = {"danger-full-access": "dangerFullAccess", "workspace-write": "workspaceWrite", "read-only": "readOnly"}
    fields = {"writable_roots": "writableRoots", "network_access": "networkAccess",
              "exclude_tmpdir_env_var": "excludeTmpdirEnvVar", "exclude_slash_tmp": "excludeSlashTmp"}
    path = codex_rollout(thread_id)
    for line in reversed(_tail_lines(path, 4_000_000) if path else []):
        if '"turn_context"' not in line:
            continue
        try:
            row = json.loads(line)
            old = row["payload"]["sandbox_policy"] if row.get("type") == "turn_context" else None
            if not old:
                continue
            if old.get("type") not in names:
                return {}
            return {"sandboxPolicy": {"type": names[old["type"]], **(
                {new: old[key] for key, new in fields.items() if key in old} if old["type"] == "workspace-write" else {})}}
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return {}


APPROVAL_EVERY = 10       # 沒有視窗的 Codex 正在回答私訊時，隔幾秒看一次它是不是停在等核准
_approvals = {}           # {session: {"looked": 上次看的時間, "told": 說過的那幾則}}


def codex_approvals(agents, now=None):
    """Codex 在背景回答私訊、停下來等使用者按核准，而他沒有開著視窗：在私訊裡說，不讓他一直等。
    開了視窗就會看到那個詢問，按完它接著做。"""
    from rooms import windows
    now = now or time.time()
    for a in agents:
        sid, dm = a["session"], a.get("dm") or {}
        seqs = [w["seq"] for w in dm.get("waiting") or [] if not w.get("typed")]
        if a.get("kind") != "codex" or not seqs or a.get("window"):
            continue
        book = _approvals.setdefault(sid, {"looked": 0, "told": None})
        if book["told"] == seqs or now - book["looked"] < APPROVAL_EVERY:
            continue
        book["looked"] = now
        where = locate(sid)
        if not where or where[0] != "cli" or not where[1]:
            continue
        state, error = adapter("cli", where[1], {"method": "thread/state", "params": {"threadId": sid}})
        flags = [] if error else (state.get("threadRuntimeStatus") or {}).get("activeFlags") or []
        if "waitingOnApproval" not in flags or windows.codex_watched(sid):
            continue
        book["told"] = seqs
        call("POST", "/api/delivery", session=sid, action="needs_approval", notify=[USER], rooms=[dm["room_id"]],
             detail=tr("它停下來等你按核准。按「開視窗」就看得到它在問什麼，按完它會接著做"))


def codex_turn_ends(thread_id):
    """這個 Codex 對話最近結束的幾輪（紀錄檔尾端），舊的在前：[{"turn", "at", "text", "aborted"}]。
    task_complete 帶著那一輪最後的回答（last_agent_message），跟視窗裡看到的是同一段；被使用者中斷的是 turn_aborted。"""
    path = codex_rollout(thread_id)
    if not path:
        return []
    ends = []
    for line in _tail_lines(path, 4_000_000):
        if '"task_complete"' not in line and '"turn_aborted"' not in line:
            continue
        try:
            row = json.loads(line)
            p = row["payload"]
            if row.get("type") == "event_msg" and p.get("type") in ("task_complete", "turn_aborted"):
                at = datetime.datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp()
                ends.append({"turn": p.get("turn_id") or "", "at": at, "text": p.get("last_agent_message") or "",
                             "aborted": p["type"] == "turn_aborted"})
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return ends


_contacts = set()          # 使用者指定的聯絡助手（主迴圈每圈更新）


def wants_letters(session):
    return session in _contacts


def codex_other_tools(home):
    """這個 Codex 帳號接了哪些房間以外的 MCP 工具；有房間的 PreToolUse hook 就回空的，那些工具它擋得住。"""
    import tomllib
    try:
        with open(os.path.join(home or "", "config.toml"), "rb") as fh:
            servers = tomllib.load(fh).get("mcp_servers") or {}
    except (OSError, ValueError):
        return []
    others = sorted(n for n, s in servers.items() if n != "agent-rooms" and isinstance(s, dict) and s.get("enabled") is not False)
    return others if others and not isolate.locks_tools(os.path.join(home, "hooks.json")) else []


def letter_sandbox(session, policy=None, clear=False):
    """讀信之前這個 Codex 對話用的沙盒（policy：記下來；clear：還過了，忘掉）。"""
    path = os.path.expanduser(f"~/.local/state/agent-rooms/letter-sandbox/{session}.json")
    if policy:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(policy, fh)
    try:
        if clear:
            return os.remove(path)
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


LETTER_LOST = 10           # 讀信那一輪沒在跑了、也沒交回話，過這麼久就當它斷了（Stop hook 交回話要幾秒）
_letters_quiet = {}        # {session: 從什麼時候起沒看到它在跑}


def codex_last_start(session):
    """這個 Codex 對話最近一輪是什麼時候開始的。"""
    path = codex_rollout(session)
    for line in reversed(_tail_lines(path, 1_000_000) if path else []):
        if '"task_started"' in line:
            try:
                return datetime.datetime.fromisoformat(json.loads(line)["timestamp"].replace("Z", "+00:00")).timestamp()
            except (ValueError, KeyError, TypeError):
                continue
    return 0


_windows_seen = {}         # {session: 最近一次問到 Windows 那個程式還在的時間}
WINDOWS_ASK = 30           # 問一次要開一個 Windows 程式：隔這麼久才再問


def windows_reading(session, now):
    """讀信那一輪在 Windows 版 Claude 上：還在跑嗎。它不在這台的帳號裡，in_turn 看不到。
    被強制結束的視窗，登記檔會一直寫著 busy，所以隔一陣子真的問一次。"""
    from rooms import cli
    window = win_claude.of_letter(cli.data_dir(), session)
    if not window or window.status() != "busy":
        return False
    if now - _windows_seen.get(session, 0) >= WINDOWS_ASK:
        if window.running() is False:
            return False
        _windows_seen[session] = now
    return True


def letter_ends(agents, now=None):
    """讀朋友來信的那一輪，沒有 hook 可以說它結束的兩種情況：
      - 被按掉、視窗關了：跟核心說它沒讀完，工具才等得到使用者來解開
      - Codex 的視窗：讀完之後又開始的一輪，一定是使用者自己打的（工具鎖著時房間什麼都不送），把工具還給它"""
    now = now or time.time()
    _contacts.clear()
    _contacts.update(a["session"] for a in agents if a.get("contact"))
    for a in agents:
        sid, letter = a["session"], a.get("letter")
        if not letter:
            _letters_quiet.pop(sid, None)
            _windows_seen.pop(sid, None)
            continue
        if not letter["reading"]:
            if a.get("kind") == "codex" and codex_last_start(sid) > letter["at"] + 1:
                call("POST", "/api/letters/owner", session=sid)
            continue
        if in_turn(sid) or windows_reading(sid, now) or a.get("kind") == "claude" and hook_waiting(sid) and now - letter["at"] < LETTER_LOST:
            _letters_quiet.pop(sid, None)
        elif now - _letters_quiet.setdefault(sid, now) >= LETTER_LOST:
            _letters_quiet.pop(sid)
            call("POST", "/api/dm/answer", session=sid, text="", why=tr("它讀信讀到一半停了，沒有轉述完。"))


BACKGROUND_SETTLE = 5     # 沒對到私訊的一輪，結束這麼久之後才當成背景：剛插進去的私訊，核心可能還沒記到是哪一輪（秒）
_codex_background = {}    # 有私訊頻道的 Codex：{session: {"since": 從什麼時候起算, "done": 交過的 turn, "path", "looked", "size"}}


def codex_background(session, now):
    """這個有私訊頻道的 Codex 有沒有新結束的一輪要看：回它的紀錄；紀錄檔從上次看完到現在沒變就回 None（每 3 秒問一次，不能每次都重讀）。
    從轉送程式第一次看到它起算，之前的舊輪不補貼；重啟前房間叫醒的那一輪記在核心（room_turn），照樣貼得到。"""
    book = _codex_background.setdefault(session, {"since": now, "done": set(), "path": None, "looked": 0, "size": -1})
    if now - book["looked"] > 30 or not book["path"]:       # 找檔案要翻每一天的資料夾
        book.update(path=codex_rollout(session), looked=now)
    try:
        size = os.path.getsize(book["path"]) if book["path"] else -1
    except OSError:
        book["path"], size = None, -1
    if size < 0 or size == book["size"]:
        return None
    book["next"] = size
    return book


def codex_dm_answers(agents, now=None):
    """Codex 的一輪結束了就把寫的文字交給核心：有私訊在等的貼進對話頻道，房間叫醒的存過程，有頻道但沒人在等的標成背景貼。
    在等什麼記在核心，轉送程式重啟後接著等。知道 turn id 的照 id 對；不知道的（送出結果不確定）取送進去之後最先結束的那一輪。
    now：agents 是什麼時候問來的。"""
    now = now or time.time()
    for a in agents:
        waiting = (a.get("dm") or {}).get("waiting") or []
        room = a.get("room_turn")
        if a.get("kind") != "codex":
            continue
        book = codex_background(a["session"], now) if a.get("dm") else None
        if not (waiting or room or book):
            continue
        done, early = _codex_background.get(a["session"], {}).get("done", set()), False
        for end in codex_turn_ends(a["session"]):
            seqs = [w["seq"] for w in waiting if (w["turn"] == end["turn"] if w.get("turn") else end["at"] >= w["at"])]
            woken = bool(room) and (room["turn"] == end["turn"] if room.get("turn") else end["at"] >= room["at"])
            if woken:
                room = None
            if not seqs:
                if not woken and (not book or end["at"] <= book["since"] or end["turn"] in done):
                    continue
                if a.get("dm") and end["at"] > now - BACKGROUND_SETTLE:
                    early = True                      # 下一圈再看
                    continue
            waiting = [w for w in waiting if w["seq"] not in seqs]
            parts = turntext.codex_rollout(codex_rollout(a["session"]) or "", end["turn"])
            call("POST", "/api/dm/answer", session=a["session"], text=end["text"], turn=end["turn"], seqs=seqs,
                 parts=turntext.with_last(parts, end["text"], end["at"]) if parts else None,
                 why=tr("這一輪被中斷了，沒有做完。") if end["aborted"] else "")
            done.add(end["turn"])
            if seqs:
                log(a["session"], tr("私訊的回答貼進對話頻道"), seqs)
        if book and not early:
            book["size"] = book["next"]               # 這份看完了；還有太新的就下一圈再看


def spawn_claude(cwd, account, model=None, effort=None, mode=None, isolated=False):
    """房間開的 Claude 成員：沒有視窗，每一批訊息由轉送程式跑一次 `claude -p` 接著同一個對話。

    這裡只記下設定（帳號、模型、推理強度、權限、工作資料夾、要不要隔離），第一則訊息送進去時才真的開出對話。
    回 (session id, 帳號資料夾)。"""
    import uuid
    if account not in CLAUDE_NAMES:
        raise RuntimeError(tr("沒有這個 Claude 帳號：{0}（有：{1}；在 ROOMS_CLAUDE_HOMES 設）", account, tr('、').join(CLAUDE_NAMES)))
    session = str(uuid.uuid4())
    os.makedirs(CLAUDE_MEMBERS, exist_ok=True)
    member = {"account": account, "home": CLAUDE_NAMES[account], "cwd": cwd, "model": model, "effort": effort,
              "mode": mode or "auto", "isolated": bool(isolated), "started": False}
    with open(os.path.join(CLAUDE_MEMBERS, session + ".json"), "w", encoding="utf-8") as fh:
        json.dump(member, fh, ensure_ascii=False, indent=1)
    return session, CLAUDE_NAMES[account]


def claude_member(session):
    try:
        with open(os.path.join(CLAUDE_MEMBERS, session + ".json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def isolation(session, cwd):
    """這個成員設成隔離時，在 cwd 開 claude 要多帶的 (參數, 環境變數)；沒設就都是空的。"""
    if not (claude_member(session) or {}).get("isolated"):
        return [], {}
    return isolate.args(cwd), dict(isolate.ENV)


def claude_member_hint(session, member):
    session = member.get("conversation") or session          # 在別台機器跑的：核心登記的身分不是對話的 id
    args, env = isolation(session, member["cwd"])
    if args:
        return tr("{0} CLAUDE_CONFIG_DIR={1} claude --resume {2} {3}（在 {4}）", " ".join(f"{k}={v}" for k, v in env.items()),
                  member['home'], session, shlex.join(args), member['cwd'])
    return tr("CLAUDE_CONFIG_DIR={0} claude --resume {1}（在 {2}）", member['home'], session, member['cwd'])


def claude_homes():
    """這台機器上的 Claude 帳號資料夾：預設的那個加上 ROOMS_CLAUDE_HOMES 列的（視窗可能開在任何一個帳號）。"""
    return list(dict.fromkeys([CLAUDE_HOME] + list(CLAUDE_NAMES.values())))


def claude_account(home):
    """這個 Claude 帳號資料夾的帳號名（跟 room quota 列的一樣）。"""
    names = {os.path.realpath(h): n for n, h in CLAUDE_NAMES.items()}
    names.setdefault(os.path.realpath(CLAUDE_HOME), os.path.basename(CLAUDE_HOME.rstrip("/")).lstrip("."))
    return names.get(os.path.realpath(home), os.path.basename(home.rstrip("/")))


def claude_alive(session, exclude=()):
    """有沒有程式開著這個 Claude 對話：<帳號>/sessions/<pid>.json 記著 pid 與對話 id，pid 還在、啟動時間對得上才算。
    exclude：不算的 pid（房間成員在背景跑的 claude -p 也會登記在這裡，問「有沒有視窗」時要扣掉它）。"""
    for path in [p for home in claude_homes() for p in glob.glob(os.path.join(home, "sessions", "*.json"))]:
        try:
            with open(path, encoding="utf-8") as fh:
                info = json.load(fh)
            if info.get("sessionId") != session or info.get("pid") in exclude:
                continue
            if not procs.alive(info["pid"]):
                continue
            # Linux 上 procStart 跟 /proc 的啟動時間同一種單位，對得上才算（pid 可能被重用）；macOS 只看 pid 還在
            started = procs.start_time(info["pid"]) if procs.LINUX else None
            if not info.get("procStart") or started is None or str(info["procStart"]) == started:
                return True
        except (OSError, ValueError, KeyError, IndexError):
            continue
    # 剛開的視窗停在啟動畫面（例如信任資料夾的確認）時還沒登記，但程式已經在了
    for pid, args in procs.all_args():
        if pid not in exclude and "--resume" in args and session in args and any(a.endswith("claude") for a in args[:2]):
            return True
    return False


def window_alive(session):
    """有視窗開著這個對話（扣掉房間在背景跑的那個 claude -p）。"""
    pid = background_pid(session)
    return claude_alive(session, exclude=(pid,) if pid else ())


def open_after_path(session):
    """使用者按了「做完自動開」：背景這一輪跑完就開視窗；這段時間轉送程式不再開下一輪（不然會跟視窗搶同一個對話）。"""
    return os.path.join(CLAUDE_MEMBERS, "open-after", session)


OPENING = 60              # 叫視窗開之後，它最慢這麼久會起來（跟頁面「正在開視窗」等的時間一樣）


def window_script(session):
    """開視窗用的腳本；每個開視窗的入口都會重寫它，所以它的修改時間就是上次叫視窗開的時間。"""
    return os.path.join(os.path.expanduser("~/.local/state/agent-rooms"), f"reopen-{session}.sh")


def window_coming(session):
    """剛叫這個對話的視窗開、可能還沒起來：這時不在背景跑一輪，等它起來把訊息收走。
    起來又馬上關掉的也會等滿這段時間：晚一點送，好過兩邊同時寫同一個對話。"""
    at = reopened(session)[1]
    try:
        at = max(at, os.path.getmtime(window_script(session)))
    except OSError:
        pass
    return time.time() - at < OPENING


@contextlib.contextmanager
def claude_gate(session):
    """「看有沒有人開著這個 Claude 對話，沒有就開」一次只有一個程式做：轉送程式開背景那一輪、小幫手開視窗都要先拿到。
    不鎖的話，兩邊可能同時看到沒人開著，結果都開了。"""
    folder = os.path.join(CLAUDE_MEMBERS, "gate")
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, session), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def codex_turn_running(thread_id):
    """這個 Codex 對話現在有一輪在跑嗎：看紀錄檔最後一個 task_started 之後有沒有 task_complete／turn_aborted。"""
    files = glob.glob(os.path.join(WSL_SESSIONS, "*", "*", "*", f"*{thread_id}*.jsonl"))
    if not files:
        return False
    try:
        with open(max(files, key=os.path.getmtime), "rb") as fh:
            fh.seek(max(0, os.path.getsize(fh.name) - 512 * 1024))
            tail = fh.read().decode("utf-8", "replace")
    except OSError:
        return False
    started = max(tail.rfind('"type":"task_started"'), tail.rfind('"type": "task_started"'))
    ended = max(tail.rfind(k) for k in ('"type":"task_complete"', '"type": "task_complete"',
                                         '"type":"turn_aborted"', '"type": "turn_aborted"'))
    return started > ended


def in_turn(session):
    """這個對話此刻是不是在跑一輪（發言時用：一輪裡寫到自己的名字不叫醒自己）。
    房間在背景跑的 claude -p、Claude 視窗狀態是忙、Codex 紀錄檔最後一輪還沒結束，都算。"""
    if background_pid(session) or claude_idle(session) is False:
        return True
    return codex_turn_running(session)


def claude_idle(session):
    """開著這個對話的視窗是不是閒著（<帳號>/sessions/<pid>.json 的 status）；找不到當作不知道（None）。"""
    for path in [p for home in claude_homes() for p in glob.glob(os.path.join(home, "sessions", "*.json"))]:
        try:
            with open(path, encoding="utf-8") as fh:
                info = json.load(fh)
            if info.get("sessionId") == session and procs.alive(info["pid"]):
                return info.get("status") == "idle"
        except (OSError, ValueError, KeyError):
            continue
    return None


def shell_windows():
    """包在輸入外殼裡的 Claude 視窗：{對話 id: pid}。對話 id 讀那個 pid 現在的登記檔，不記開視窗時的：
    同一個視窗 /clear、/resume 之後就換了對話，照舊的 id 送會打進別的對話。"""
    from rooms import windows
    found = {}
    for sock in glob.glob(os.path.join(ptyshell.folder(), "*.sock")):
        pid = os.path.basename(sock)[:-len(".sock")]
        for home in claude_homes():
            try:
                with open(os.path.join(home, "sessions", pid + ".json"), encoding="utf-8") as fh:
                    info = json.load(fh)
                if info.get("sessionId") and windows._alive(info):
                    found[info["sessionId"]] = int(pid)
            except (OSError, ValueError, AttributeError):
                continue
    return found


def window_status(session):
    """這個 Claude 對話的視窗現在的狀態（busy、idle、shell…），沒有視窗回 None。"""
    from rooms import windows
    return windows.claude_status(claude_homes(), session)


def hook_waiting(session):
    """這個對話的 Stop／SessionStart hook 還在背景等房間嗎（room hook 等的時候把自己的 pid 寫在這個檔）。"""
    import tempfile
    try:
        with open(os.path.join(tempfile.gettempdir(), f"agent-rooms-wait-{session}")) as fh:
            pid = int(fh.read().strip())
    except (OSError, ValueError):
        return False
    return any("room" in a for a in procs.args(pid) or ())    # pid 可能被別的程式重用：要確定還是 room hook


SHELL_GRACE = 3           # 視窗閒著、沒有 hook 在等，這麼久才從外殼打：一輪剛做完時，新的 hook 正要起來接手
HOOK_GRACE = 90           # 視窗閒著、訊息等了這麼久還沒有 hook 在等，就當作 hook 已經結束


def claude_transcript_path(session):
    """這個對話的紀錄檔在哪：(路徑, 帳號資料夾)；找不到回 None。只看檔名，不讀內容。
    每個成員每分鐘都要問一次（額度卡住、讀最後幾行），對話檔可以到幾百 MB，不能為了找路徑把整份讀過。"""
    found = sorted(((p, home) for home in claude_homes()
                    for p in glob.glob(os.path.join(home, "projects", "*", session + ".jsonl"))),
                   key=lambda x: os.path.getmtime(x[0]), reverse=True)
    return found[0] if found else None


_owner_cache = {}


def remember_claude_home(session, home):
    """記下這個對話這次用哪個帳號資料夾（開視窗、背景跑一輪、看到視窗開著時都記）。"""
    if not session or not home:
        return
    path = os.path.join(CLAUDE_MEMBERS, "last-home", session)
    try:
        with open(path, encoding="utf-8") as fh:
            if fh.read().strip() == home:
                return
    except OSError:
        pass
    os.makedirs(os.path.join(CLAUDE_MEMBERS, "last-home"), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(home)


def claude_live_homes():
    """有程式開著的 Claude 對話各在哪個帳號：{session: 帳號資料夾}（<帳號>/sessions/<pid>.json、pid 還活著）。"""
    live = {}
    for home in claude_homes():
        for path in glob.glob(os.path.join(home, "sessions", "*.json")):
            try:
                with open(path, encoding="utf-8") as fh:
                    info = json.load(fh)
                if info.get("sessionId") and procs.alive(info.get("pid")):
                    live[info["sessionId"]] = home
            except (OSError, ValueError, TypeError):
                continue
    return live


def _owner_of(path):
    """紀錄檔裡最後一個 session-owner 的帳號 id（互動視窗開的時候寫）。檔案沒變就用上次讀的結果：紀錄檔可以到幾百 MB。"""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (st.st_ino, st.st_size, st.st_mtime_ns)
    hit = _owner_cache.get(path)
    if hit and hit[0] == key:
        return hit[1]
    owner = None
    with open(path, "rb") as fh:
        for line in fh:
            if line.startswith(b'{"type":"session-owner"'):
                try:
                    owner = json.loads(line).get("accountUuid") or owner
                except ValueError:
                    pass
    _owner_cache[path] = (key, owner)
    return owner


def claude_home_for(session, live=None, owner=None, paths=None):
    """這個 Claude 對話「上次用的帳號」：畫面顯示的帳號、按「開視窗」沒選帳號時用的帳號、自動接回用的帳號都問這裡，
    三處不能各算各的（2026-12-21：畫面寫 Claude、按開視窗卻開成 claude2）。
    順序：開著的視窗 → 房間記下的上次（開視窗、背景跑、看到開著都記）→ 紀錄裡最後的 session-owner → 成員設定的帳號。
    都沒有回 None。live：{session: 帳號資料夾}，呼叫端已經掃過就傳進來；owner：呼叫端已經讀到的 session-owner；
    paths：{session: 紀錄檔}，一次問很多個對話時先掃好（每 15 秒問幾百個，不能每個都去翻資料夾）。"""
    live = claude_live_homes() if live is None else live
    if live.get(session):
        return live[session]
    try:
        with open(os.path.join(CLAUDE_MEMBERS, "last-home", session), encoding="utf-8") as fh:
            seen = fh.read().strip()
        if seen:
            return seen
    except OSError:
        pass
    if owner is None:
        path = paths.get(session) if paths is not None else (claude_transcript_path(session) or [None])[0]
        owner = _owner_of(path) if path else None
    if owner:
        from rooms import claude_records
        home = next((h for h in claude_homes() if (claude_records.account_of(h) or (None,))[0] == owner), None)
        if home:
            return home
    return (claude_member(session) or {}).get("home")


def claude_transcript(session):
    """這台機器上（不是 Windows 桌面版）的對話紀錄：回傳 (紀錄路徑, 工作資料夾, 權限模式, 帳號資料夾, 紀錄裡的權限模式)；
    找不到回 None。權限模式＝帳號資料夾那個帳號設定的預設，沒設才用紀錄裡最後一次的。
    每個帳號都找：額度用完換帳號開的視窗，紀錄在另一個帳號底下；兩邊都有就取最近寫過的那份。"""
    where = claude_transcript_path(session)
    if not where:
        return None
    found, home = [where[0]], where[1]
    cwd, mode, owner = None, None, None
    with open(found[0], encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if '"cwd"' not in line and '"permission-mode"' not in line and '"session-owner"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("type") == "session-owner":
                owner = row.get("accountUuid") or owner
                continue
            if row.get("type") == "permission-mode":
                mode = row.get("permissionMode") or mode
            cwd = cwd or row.get("cwd")     # 開始時的資料夾：記憶與專案指示照它載入；中途 cd 去的地方不算
    # 兩個帳號資料夾共用同一份紀錄檔時（修改時間一樣，分不出最近是誰寫的），照最後一次開它的帳號：
    # 不然沒選帳號按「開視窗」、自動接回，都會回到排第一的主帳號（2026-12-20：用 claude2 開過，按開視窗又回大帳）
    home = claude_home_for(session, owner=owner) or home
    # 使用者在設定裡定了預設權限模式，就照設定：對話紀錄裡的模式只是它上次被開成什麼，
    # 照紀錄會把使用者後來改的預設蓋掉（2026-12-07：預設改 bypass 了，接回的視窗還是 auto）
    # 最後一個是紀錄裡的模式：選另一個帳號開時，權限模式要照那個帳號的設定（configured_mode(那個帳號) or 它）重算
    return found[0], cwd or os.path.expanduser("~"), configured_mode(home) or mode, home, mode


def configured_mode(home):
    """這個帳號 settings.json 裡的 permissions.defaultMode；沒設或讀不到回 None。"""
    try:
        with open(os.path.join(home, "settings.json"), encoding="utf-8") as fh:
            return (json.load(fh).get("permissions") or {}).get("defaultMode") or None
    except (OSError, ValueError, AttributeError):
        return None


# 重開的視窗不帶長效 token：長效 token 只有推論權限，帶了之後 Remote Control 等要完整登入的功能都不能用。
# 長效 token 只給背景成員（claude -p）用。


def had_remote_control(session):
    """這個對話開過 Remote Control 嗎（紀錄裡有 bridge-session 列）。
    Claude Code 2.1.339 起接回對話不再自己接上 RC，要啟動時帶 --remote-control；
    只對開過的帶，沒開過的維持原樣，不讓每個視窗都出現在手機上。
    換帳號用的清理會拿掉 bridge-session 列，拿掉前記在 claude_records 的清單裡，兩邊都要看。"""
    from rooms import claude_records
    if claude_records.had_remote_control(session):
        return True
    for home in claude_homes():
        for p in glob.glob(os.path.join(home, "projects", "*", session + ".jsonl")):
            try:
                with open(p, encoding="utf-8", errors="replace") as fh:
                    if any('"type":"bridge-session"' in line for line in fh):
                        return True
            except OSError:
                continue
    return False


def prepare_resume(path, home, session=""):
    """接回 Claude 對話之前（房間開視窗、room pick 都走這裡）：讀一次紀錄檔，把帳號紀錄原地改成 home 的帳號，
    並照「同帳號看最後的 RC 狀態、換帳號不帶」決定要不要 --remote-control。讀寫失敗當作不帶、不改。"""
    from rooms import claude_records
    try:
        return claude_records.prepare(path, home, claude_homes(), log=lambda *a: log(session, *a))
    except OSError as error:
        log(session, tr("改寫帳號紀錄失敗"), error)
        return {"changed": 0, "skipped": [], "remote_control": False, "same_account": True}


def window_accounts(kind):
    """開視窗時可以選的帳號：[{"name", "home"}]，第一個是預設的。名字照額度欄（rooms/quota.py）的叫法。
    兩個資料夾其實是同一個資料夾或登入同一個帳號的只列一次；可選的不到兩個就回空清單（畫面上不出現選單）。"""
    try:
        from rooms import quota
        named = {os.path.realpath(os.path.expanduser(r.get("home", ""))): r["name"]
                 for r in quota.accounts() if r.get("kind") == kind and r.get("name")}
    except Exception:
        named = {}
    if kind == "claude":
        from rooms import claude_records
        by_path = {p: n for n, p in CLAUDE_NAMES.items()}
        homes = claude_homes()
    elif kind == "codex":
        by_path, homes = NAMES, ACCOUNTS
    else:
        return []
    rows, seen = [], set()
    for home in homes:
        real = os.path.realpath(home)
        key = real
        if kind == "claude":
            acct = claude_records.account_of(home)
            if not acct:
                continue                      # 沒登入的資料夾開不了
            key = acct[0]
        if real in seen or key in seen:
            continue
        seen.update((real, key))
        rows.append({"name": named.get(real) or by_path.get(home, "").lstrip(".") or os.path.basename(home).lstrip("."),
                     "home": home})
    return rows if len(rows) >= 2 else []


def account_home(kind, name):
    """照帳號名字找帳號資料夾（只認 window_accounts 列出來的，不收外來路徑）；找不到回 None。"""
    return next((r["home"] for r in window_accounts(kind) if r["name"] == name), None)


REOPEN_PROMPT = "你的視窗關掉了，房間有人找你；新訊息附在下面，照平常處理。"


def pty_enabled():
    """輸入外殼開著沒（ROOMS_PTY_SHELL=off 關掉），而且 python 和外殼的檔案都還在。"""
    if os.environ.get("ROOMS_PTY_SHELL", "").strip().lower() in ("off", "0", "no", "false") or not sys.executable:
        return False
    return os.access(sys.executable, os.X_OK) and os.path.isfile(os.path.join(ROOT, "rooms", "ptyshell.py"))


def wrapped(args):
    """在目前終端機直接換成 claude 的地方（room pick）：用輸入外殼包起來，房間才能把「立刻送」打進去。"""
    if not pty_enabled():
        return list(args)
    return [sys.executable, "-P", os.path.join(ROOT, "rooms", "ptyshell.py"), "--"] + list(args)


def window_exec(args):
    """視窗腳本的最後一段：用輸入外殼包起來開（ROOMS_PTY_SHELL=off 就不包）。
    python 或外殼的檔案不見了（repo 搬走）就照沒包的開，視窗一定開得起來。"""
    quoted = " ".join(shlex.quote(a) for a in args)
    plain = f"exec {quoted}\n"
    if os.environ.get("ROOMS_PTY_SHELL", "").strip().lower() in ("off", "0", "no", "false") or not sys.executable:
        return plain
    python, shell = shlex.quote(sys.executable), shlex.quote(os.path.join(ROOT, "rooms", "ptyshell.py"))
    return f"[ -x {python} ] && [ -f {shell} ] && exec {python} -P {shell} -- {quoted}\n" + plain


def open_claude(session, name, cwd, mode, home=None, prompt=REOPEN_PROMPT):
    """開一個新視窗接回這個 Claude 對話。成功回 None，不行就回原因。
    prompt=None：只接回對話、不送任何話（使用者在房間頁面按「開視窗」，要自己接著打）。"""
    try:
        worktree.ready(session)
    except (RuntimeError, OSError) as error:
        return str(error)
    if prompt == REOPEN_PROMPT:
        prompt = tr(REOPEN_MARK) + tr(REOPEN_PROMPT)
    state = os.path.expanduser("~/.local/state/agent-rooms")
    os.makedirs(state, exist_ok=True)
    # 換帳號接回：先把紀錄裡的帳號改成這次要開的帳號，電腦上不擋、Remote Control 的舊紀錄也照樣看得到
    found = claude_transcript_path(session)
    remote = prepare_resume(found[0], home or CLAUDE_HOME, session)["remote_control"] if found else False
    remember_claude_home(session, home or CLAUDE_HOME)
    if prompt:
        from rooms.cli import mark_woke
        mark_woke(session)          # 送進去的這句也會更新 acc 的 last_seen：記下來，插話判斷才不會當成使用者打字
    script = window_script(session)
    alone, alone_env = isolation(session, cwd)
    args = [CLAUDE_BIN, "--resume", session] + alone + (["--permission-mode", mode] if mode else []) \
        + (["--remote-control"] if remote else []) + ([prompt] if prompt else [])
    with open(script, "w", encoding="utf-8") as fh:
        # shell 的引號用 shlex：json.dumps 會把中文資料夾寫成 \uXXXX，bash 看不懂，cd 失敗就退回家目錄
        fh.write(tr("#!/bin/bash -l\n# 房間轉送程式產生：接回關掉的 Claude 對話\n"
                 "cd {0} || cd ~\n", shlex.quote(cwd))
                 + (f"export CLAUDE_CONFIG_DIR={shlex.quote(home)}\n" if home and home != CLAUDE_HOME else "")
                 + "".join(f"export {k}={shlex.quote(v)}\n" for k, v in alone_env.items())
                 + window_exec(args))
    os.chmod(script, 0o700)
    why = launch_window(script, name)
    if why:
        os.utime(script, (0, 0))    # 沒開成：不算剛開過（window_coming）
    return why


def _applescript(text):
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def mac_command(script, name):
    """macOS：叫「終端機」開一個新視窗跑這支腳本，標題設成成員名字。"""
    run = "exec /bin/bash -l " + shlex.quote(script)
    return ["osascript",
            "-e", 'tell application "Terminal"',
            "-e", "activate",
            "-e", f"set t to do script {_applescript(run)}",
            "-e", f"set custom title of t to {_applescript(name)}",
            "-e", "end tell"]


def _launch_mac(script, name):
    try:
        subprocess.Popen(mac_command(script, name), start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as error:
        return tr("開不了終端機：{0}", error)
    return None


# Linux 桌面：依序找得到哪個終端機就用哪個（x-terminal-emulator 是 Debian／Ubuntu 設定的預設終端機）
LINUX_TERMINALS = (("x-terminal-emulator", ["-T", "{title}", "-e"]), ("gnome-terminal", ["--title", "{title}", "--"]),
                   ("konsole", ["-p", "tabtitle={title}", "-e"]), ("xfce4-terminal", ["-T", "{title}", "-x"]),
                   ("kitty", ["--title", "{title}"]), ("alacritty", ["-t", "{title}", "-e"]), ("xterm", ["-T", "{title}", "-e"]))


def linux_command(script, name):
    """Linux 桌面開新終端機跑這支腳本的指令；這台一個終端機都找不到回 None。"""
    import shutil
    for exe, args in LINUX_TERMINALS:
        if shutil.which(exe):
            return [exe] + [a.format(title=name) for a in args] + ["/bin/bash", "-l", script]
    return None


def _launch_linux(script, name):
    command = linux_command(script, name)
    if not command:
        return tr("這台 Linux 找不到終端機程式（x-terminal-emulator、gnome-terminal、konsole、xterm…），可以設 ROOMS_CLAUDE_OPEN")
    try:
        subprocess.Popen(command, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as error:
        return tr("開不了終端機：{0}", error)
    return None


THREAD_CLOSING = "is closing; retry thread/resume after the thread is closed"


def launch_window(script, name):
    """在使用者的桌面開一個新終端機跑這支腳本。成功回 None，不行就回原因。"""
    if CLAUDE_OPEN:
        command = CLAUDE_OPEN.format(script=script, title=name)
        subprocess.Popen(command, shell=True, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return None
    system = paths.system()
    if system == "darwin":
        return _launch_mac(script, name)
    if system == "linux":
        return _launch_linux(script, name)
    home = paths.windows_home()
    if not home:
        return tr("找不到 Windows 的使用者資料夾，開不了 Windows Terminal（可以設 ROOMS_CLAUDE_OPEN 或 ROOMS_WINDOWS_HOME）")
    wt = home / "AppData" / "Local" / "Microsoft" / "WindowsApps" / "wt.exe"
    distro = paths.wsl_distro()         # 照 README 用系統服務跑時沒有 WSL_DISTRO_NAME；猜成 Ubuntu 會開到別的發行版，視窗一閃就關
    wsl = ["wsl.exe"] + (["-d", distro] if distro else []) + ["--", "bash", "-l", script]
    # 沒裝 Windows Terminal（Win10 常見）改用 cmd 的 start。start 的第一個參數有引號才當標題，
    # WSL 只在參數有空白或是空字串時加引號，所以標題傳空字串；傳名字的話「user」這種名字會被當成要執行的程式。
    if wt.exists():
        subprocess.Popen([str(wt), "-w", "new", "--title", name] + wsl, cwd="/mnt/c", start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return None
    command = ["/mnt/c/Windows/system32/cmd.exe", "/c", "start", ""] + wsl
    try:
        proc = subprocess.Popen(command, cwd="/mnt/c", start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except OSError as error:
        return tr("開不了 Windows 的終端機：{0}", error)
    try:
        err = proc.communicate(timeout=3)[1]
    except subprocess.TimeoutExpired:
        return None
    if proc.returncode:
        lines = err.decode("utf-8", "replace").strip().splitlines()
        return tr("開不了 Windows 的終端機：{0}", lines[-1] if lines else proc.returncode)
    return None


def codex_target(thread_id):
    """接手這個 Codex 對話要用的 (帳號資料夾, 工作資料夾)；這台電腦上沒有這個對話回 None。
    帳號照開成員時記的；沒記就問哪個帳號的背景服務掛著它，都沒有用第一個帳號。"""
    files = glob.glob(os.path.join(WSL_SESSIONS, "*", "*", "*", f"*{thread_id}*.jsonl"))
    member = codex_member(thread_id)
    if not files and not member:
        return None
    home = member.get("home")
    if home not in ACCOUNTS:
        found = locate(thread_id)
        sock = found[1] if found else None
        home = next((h for h in ACCOUNTS if sock and sock == _sock_path(h)), ACCOUNTS[0])
    cwd = None
    for f in files[:1]:
        try:
            with open(f, encoding="utf-8") as fh:
                cwd = (json.loads(fh.readline()).get("payload") or {}).get("cwd")
        except (OSError, ValueError):
            pass
    return home, cwd or os.path.expanduser("~")


def open_codex(thread_id, name, home, cwd):
    """開新視窗接手 Codex 對話：不帶 -c 這類參數，`codex resume` 會接上那個帳號的背景服務，
    跟房間送訊息用的是同一個對話，不會兩邊各寫各的（帶了參數的視窗會自己獨立跑）。"""
    try:
        worktree.ready(thread_id)
    except (RuntimeError, OSError) as error:
        return str(error)
    state = os.path.expanduser("~/.local/state/agent-rooms")
    os.makedirs(state, exist_ok=True)
    script = window_script(thread_id)
    exe = paths.codex_bin(home)
    with open(script, "w", encoding="utf-8") as fh:
        fh.write(tr("#!/bin/bash -l\n# 房間轉送程式產生：接手 Codex 對話\n"
                 "cd {0} || cd ~\n", shlex.quote(cwd))
                 + (f"export CODEX_HOME={shlex.quote(home)}\n" if os.path.realpath(home) != os.path.realpath(os.path.expanduser("~/.codex")) else "")
                 + window_exec([exe, "resume", thread_id]))
    os.chmod(script, 0o700)
    why = launch_window(script, name)
    if why:
        os.utime(script, (0, 0))    # 沒開成：不算剛開過（window_coming）
    return why


def new_window(kind, key, home, cwd):
    """開新視窗跑全新的 claude／codex（網頁的「開一個新對話」）。成功回 None，不行就回原因。
    key：Claude 是先指定好的對話 id；Codex 的 id 由它自己取，key 只用來取腳本的檔名。
    Codex 不帶任何參數：這樣它才會接上那個帳號的背景服務，房間之後才送得進去（見 open_codex）。"""
    state = os.path.expanduser("~/.local/state/agent-rooms")
    os.makedirs(state, exist_ok=True)
    if kind == "claude":
        args, var, default = [CLAUDE_BIN, "--session-id", key], "CLAUDE_CONFIG_DIR", "~/.claude"
    else:
        args, var, default = [paths.codex_bin(home)], "CODEX_HOME", "~/.codex"
    script = window_script(key)
    with open(script, "w", encoding="utf-8") as fh:
        fh.write(tr("#!/bin/bash -l\n# 房間本機小幫手產生：開一個新對話\n"
                 "cd {0} || cd ~\n", shlex.quote(cwd))
                 + (f"export {var}={shlex.quote(home)}\n" if os.path.realpath(home) != os.path.realpath(os.path.expanduser(default)) else "")
                 + window_exec(args))
    os.chmod(script, 0o700)
    why = launch_window(script, os.path.basename(cwd.rstrip("/")) or kind)
    if why:
        os.utime(script, (0, 0))    # 沒開成：不算剛開過（window_coming）
    return why


def calls_for(session, events, now=None):
    """這批裡真的在找他的：發言或任務、叫醒名單有他、而且是最近的。"""
    now = now or time.time()
    fresh = []
    for e in events:
        try:
            at = datetime.datetime.fromisoformat(e["at"]).timestamp()
        except (KeyError, ValueError):
            continue
        fresh_for = SELF_RETRY * (SELF_TRIES + 1) if e.get("self_call") else REOPEN_FRESH   # @自己 會重試，放寬
        if (e.get("type") in ("post", "task") or e.get("wake_check")) and session in (e.get("wake") or ()) and now - at < fresh_for:
            fresh.append(e)
    return fresh


def same_batch(events, opened):
    """這批訊息是不是上次開視窗時就在了。編號是各房間自己數的，不能跨房比，所以用時間：
    全部都比上次開視窗早，才算同一批。"""
    if not opened:
        return False
    try:
        newest = max(datetime.datetime.fromisoformat(e["at"]).timestamp() for e in events)
    except (KeyError, ValueError):
        return False
    return newest <= opened


def reopened(session, seq=None):
    """開過視窗的那一批到第幾則（存檔：轉送程式重啟也不會同一批再開一次）。"""
    path = os.path.expanduser(f"~/.local/state/agent-rooms/reopen-{session}.seq")
    if seq is not None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(f"{seq} {time.time()}")
    try:
        with open(path) as fh:
            got, at = fh.read().split()
        return int(got), float(at)
    except (OSError, ValueError):
        return 0, 0.0


# 額度用完的訊息（「You've hit your session limit」「You've hit your 5-hour limit」「…weekly limit」）
QUOTA_HIT = re.compile(r"hit your [\w -]*limit", re.I)
# 模型端的安全過濾擋下這一輪（不是額度、不是程式錯）。擋過的對話再送還是會被擋，錯誤訊息自己建議換模型。
SAFEGUARD_HIT = re.compile(r"safeguards flagged", re.I)
# Opus／Sonnet 5.6 的模型 ID（claude-opus-5-6、claude-sonnet-5-6[1m]…）
CLAUDE_56 = re.compile(r"(opus|sonnet)-5[-.]6(?![\d.])", re.I)


def claude_is_56(member):
    """這一輪開跑前猜成員是不是 5.6（決定要不要帶 switchModelsOnFlag=false）：指定的模型寫明 5.6，
    或用同一個模型設定（例如別名 opus）跑的上一輪實際是 5.6。模型設定換過（room model）就不沿用上一輪的結果。
    跑完以後照那一輪實際的模型重記（見 HeadlessClaudeWorker.turn），被擋時照實際的模型判規則。"""
    if CLAUDE_56.search(member.get("model") or ""):
        return True
    return bool(member.get("is_56")) and member.get("is_56_model", member.get("model") or "") == (member.get("model") or "")


def read_claude_output(stdout, stderr=""):
    """claude -p 的輸出（stream-json 一行一個事件；舊的 json 輸出是單獨一行結果，也照樣讀）。
    回傳 (結果那一行, 這一輪的模型, 被擋的事件)。沒有結果那一行時當成錯誤，帶最後一段文字。"""
    result, model, refusals, loose = None, None, [], []
    for line in (stdout or "").splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            item = None
        if not isinstance(item, dict):
            if line.strip():
                loose.append(line.strip())
            continue
        if item.get("type") == "result":
            result = item
        elif item.get("type") == "system" and item.get("subtype") == "init":
            model = item.get("model") or model
        elif item.get("subtype") in ("model_refusal_fallback", "model_refusal_no_fallback"):
            refusals.append(item)
    if result is None:
        result = {"is_error": True, "result": ("\n".join(loose) or (stderr or "").strip())[-300:]}
    return result, model, refusals


def quota_until(account, until=None):
    """Claude 帳號額度重置的時間（存檔，轉送程式重啟也記得）：之前同帳號的成員都不送，訊息留著、重置後補。"""
    path = os.path.join(CLAUDE_MEMBERS, "quota.json")
    try:
        with open(path, encoding="utf-8") as fh:
            known = json.load(fh)
    except (OSError, ValueError):
        known = {}
    if until is not None:
        known[account] = until
        known[account + "@at"] = time.time()     # 幾點記下的：之後查用量要比這個晚才算數
        os.makedirs(CLAUDE_MEMBERS, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(known, fh)
    return known.get(account, 0)


def quota_gone_why(account):
    """一輪沒留下原因就停了：這個帳號現在記著額度用完、或查到用量已滿，回一句原因；看不出來回空字串。"""
    until = quota_until(account)
    if until > time.time():
        return tr("{0} 的額度用完了，約 {1} 重置", account, datetime.datetime.fromtimestamp(until).astimezone().strftime("%H:%M"))
    home = CLAUDE_NAMES.get(account)
    try:
        from rooms import quota
        row = next((a for a in quota.accounts() if home and os.path.realpath(os.path.expanduser(a.get("home", ""))) == os.path.realpath(home)), None)
        got = quota.usage(row) if row else {}
    except Exception:                    # noqa: BLE001  查不到就照舊寫沒留下原因
        return ""
    full = [k for k in ("five_hours", "week") if ((got or {}).get(k) or {}).get("used", 0) >= 100]
    return tr("{0} 的額度用完了（查到的用量已滿）", account) if full and not (got or {}).get("error") else ""


def quota_back(account):
    """記著額度用完、還沒到重置時間，但用量查起來已經有剩（提早重置）：回 True。查不到、或那份是舊的就當還沒好。"""
    home = CLAUDE_NAMES.get(account)
    if not home:
        return False
    try:
        from rooms import quota
        row = next((a for a in quota.accounts() if os.path.realpath(os.path.expanduser(a.get("home", ""))) == os.path.realpath(home)), None)
        got = quota.usage(row) if row else {}
    except Exception:                    # noqa: BLE001  查不到就照原本記的時間等
        return False
    if not got or got.get("error") or got.get("stale"):
        return False
    path = os.path.join(CLAUDE_MEMBERS, "quota.json")
    try:
        with open(path, encoding="utf-8") as fh:
            noted = json.load(fh).get(account + "@at", 0)
    except (OSError, ValueError):
        noted = 0
    if got.get("checked", 0) <= noted + 60:  # 記下用完之前查的那份不算（快取可能還是用完前的數字）
        return False
    used = [(got.get(k) or {}).get("used") for k in ("five_hours", "week")]
    return all(isinstance(u, (int, float)) and u < 100 for u in used)


def quota_reset_at(text, now=None):
    """「You've hit your session limit · resets 4:50am (Europe/Berlin)」→ 重置時間（epoch），讀不懂回 None。
    一週額度的寫法會帶日期：「resets Oct 20, 7pm (Europe/Berlin)」。"""
    from zoneinfo import ZoneInfo
    now = now or time.time()
    m = re.search(r"resets\s+(?:([A-Z][a-z]{2})\s+(\d{1,2}),\s*)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)?\s*(?:\(([^)]+)\))?",
                  text or "", re.I)
    if not m:
        return None
    month, day, hh, mm, ampm, tz = m.groups()
    try:
        zone = ZoneInfo(tz) if tz else datetime.timezone.utc
    except Exception:
        zone = datetime.timezone.utc
    hour = int(hh) % 12 + (12 if ampm.lower() == "pm" else 0) if ampm else int(hh)
    here = datetime.datetime.fromtimestamp(now, zone)
    at = here.replace(hour=hour, minute=int(mm or 0), second=0, microsecond=0)
    if month:
        try:
            mon = datetime.datetime.strptime(month[:3].title(), "%b").month
            at = at.replace(month=mon, day=int(day))
        except ValueError:
            return None
        if at.timestamp() <= now - 86400 * 180:          # 寫的是明年一月這種
            at = at.replace(year=at.year + 1)
    elif at.timestamp() <= now:
        at += datetime.timedelta(days=1)
    return at.timestamp() + 60                      # 多等一分鐘，別剛好卡在邊上


def quota_reset(text, now=None):
    """同 quota_reset_at，讀不懂就 15 分鐘後再試。"""
    now = now or time.time()
    return quota_reset_at(text, now) or now + 900


def quota_stuck(session):
    """這個 Claude 對話是不是停在額度用完：最後一則回應是「You've hit your … limit · resets …」那種假回應，
    之後也沒有人再講話。回傳 (撞到的時間, 重置時間)；沒停在那裡、或讀不懂重置時間，回 None。"""
    found = claude_transcript_path(session)
    if not found:
        return None
    try:
        with open(found[0], "rb") as fh:
            fh.seek(max(0, os.path.getsize(found[0]) - 262144))
            lines = fh.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        msg = row.get("message") or {}
        content = msg.get("content")
        if row.get("type") == "user" and not row.get("isMeta"):
            if isinstance(content, list) and any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
                return None                         # 工具結果：那一輪還在跑
            return None                             # 撞到之後又有人講話：交給那一輪，不是卡著
        if row.get("type") != "assistant":
            continue
        text = " ".join(c.get("text", "") for c in content if isinstance(c, dict)) if isinstance(content, list) else str(content or "")
        if msg.get("model") != "<synthetic>" or not QUOTA_HIT.search(text):
            return None                             # 最後一則是正常回應
        try:
            hit = datetime.datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError):
            return None
        reset = quota_reset_at(text, hit)
        return (hit, reset) if reset else None
    return None


def quota_woken(session, hit=None):
    """額度重置後叫醒過的那一次撞到額度的時間（存檔：同一次撞到只叫一次，轉送程式重啟也記得）。"""
    path = os.path.expanduser(f"~/.local/state/agent-rooms/quota-woken-{session}")
    if hit is not None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(str(hit))
    try:
        with open(path) as fh:
            return float(fh.read().strip())
    except (OSError, ValueError):
        return 0.0


def background_pid(session):
    """這個成員在背景跑的 claude -p 的 pid；沒在跑回 0。"""
    try:
        with open(os.path.join(CLAUDE_MEMBERS, "running", session + ".pid")) as fh:
            pid = int(fh.read().strip() or 0)
    except (OSError, ValueError):
        return 0
    return pid if pid and any(session in a for a in procs.args(pid) or ()) else 0


def claude_running(session):
    """這個成員上一輪的 claude -p 還在跑嗎（轉送程式重啟時不砍它，新的轉送程式要等它跑完）。"""
    return bool(background_pid(session))


def claude_started(member, session):
    """這個對話開過了沒：看那個帳號的紀錄裡有沒有它（第一輪撞額度失敗時，對話其實已經建好了）。"""
    return member.get("started") or bool(glob.glob(os.path.join(member["home"], "projects", "*", session + ".jsonl")))


class HeadlessClaudeWorker(Worker):
    """房間開的 Claude 成員：有新的一批就跑一次 `claude -p`（同一個對話接著講），跑完才收下一批。

    沒有人能按核准：權限照開成員時給的模式（預設 auto），房間指令另外放行，回話一定送得出去。"""

    def run(self):
        while not self.stop:
            try:
                got = call("GET", "/api/listen", session=self.session, wait=30, triggers_only=1,
                           consume=0, heartbeat=0, **self.letters())
                if got.get("letter"):
                    self.read_letter()
                    continue
                if not got["events"] or self.stop:
                    continue
                self.now = bool(got.get("now"))
                if claude_running(self.session):
                    if self.now:
                        self.not_now(tr("它這一輪是房間的轉送程式重啟前開的，插不進去；這一輪做完就送"))
                    self.hold(15)               # 上一輪還在跑（轉送程式重啟前開的）：跑完才送下一批
                    continue
                if window_alive(self.session):
                    # 使用者接手了，視窗開著：交給視窗的 hook 收（或從輸入外殼打進去），不在背景另開一輪
                    if not self.type_in(got):
                        self.hold(self.window_poll(got))
                    continue
                if os.path.exists(open_after_path(self.session)):
                    time.sleep(15)              # 使用者要接手，等著開視窗
                    continue
                if self.window_first() or self.out_of_quota(self.member()["account"]):
                    continue
                room_id, events = batch_of(got)
                self.sent = [t for t in self.sent if time.time() - t < 3600]
                if len(self.sent) >= CAP_PER_HOUR and not is_dm(events) and not self.now:
                    self.note("capped", tr("一小時內已叫醒 {0} 次，先停；訊息留著", CAP_PER_HOUR), light=True)
                    self.hold(60)
                    continue
                self.turn(room_id, events)
            except Exception as error:
                log(self.session, tr("Claude 成員出錯"), error)
                time.sleep(BACKOFF["error"])

    def member(self):
        """跑一輪要用的設定：帳號（account、home）、工作資料夾、權限模式、模型。"""
        return claude_member(self.session)

    def save_member(self, member):
        with open(os.path.join(CLAUDE_MEMBERS, self.session + ".json"), "w", encoding="utf-8") as fh:
            json.dump(member, fh, ensure_ascii=False, indent=1)

    def window_first(self):
        """剛叫它的視窗開、還沒起來：等一下再看，回 True。"""
        if not window_coming(self.session):
            return False
        if self.now:
            self.not_now(tr("正在開它的視窗，開好就送進去"))
        self.hold(5)
        return True

    def out_of_quota(self, account):
        """這個帳號的額度用完了就等一下，回 True：訊息留著（游標沒推進），重置後補送。"""
        wait = quota_until(account) - time.time()
        if wait > 0 and quota_back(account):
            quota_until(account, 0)     # 提早重置了（例如使用者手動重置）：不等原本記的時間
            log(self.session, tr("額度已經可以用了，不等原本記的重置時間"))
            wait = 0
        if wait <= 0:
            return False
        if self.now:
            at = datetime.datetime.fromtimestamp(time.time() + wait).astimezone().strftime("%H:%M")
            self.not_now(tr("它的帳號額度用完了，約 {0} 重置後送", at))
        self.hold(min(wait, 60))
        return True

    def letters(self):
        """能不能收朋友的信：沒有視窗、手上沒有一輪在跑、額度還有，而且它讀的設定裡有擋工具的 hook。"""
        member = self.member()
        if (not wants_letters(self.session) or claude_running(self.session) or window_alive(self.session) or window_coming(self.session)
                or os.path.exists(open_after_path(self.session)) or quota_until(member["account"]) > time.time()):
            return {}
        project = [os.path.join(member["cwd"], ".claude", name) for name in ("settings.json", "settings.local.json")]
        if not isolate.locks_tools(*([] if member.get("isolated") else [os.path.join(member["home"], "settings.json")]), *project):
            call("POST", "/api/letters/blocked", session=self.session, why=tr("它的帳號沒有接上擋工具的 hook，再跑一次 contrib/add-room-hooks.py"))
            return {}
        return {"letters": 1}

    def read_letter(self):
        letter = call("POST", "/api/letters/take", session=self.session, busy=window_alive(self.session))
        if letter:
            self.turn(letter["room_id"], [{"seq": letter["seq"], "room_id": letter["room_id"], "dm": True, "wake": [self.session],
                                           "at": datetime.datetime.now(datetime.timezone.utc).isoformat()}], letter=letter["text"])

    def turn(self, room_id, events, prompt=None, letter=None):
        """prompt：不送這批訊息，改送這段（房間拒收代貼時補的那一輪）。letter：朋友的信，這一輪工具鎖著（見 rooms/friends/turn.py）。"""
        if not self.copy_ready(events):
            if letter:
                self.dm_done("", tr("這一輪沒跑完。"))
            return
        member = self.member()
        text = letter or (self.compose(room_id, events) if prompt is None else prompt)
        is_56 = claude_is_56(member)
        proc = self.launch(member, is_56, **({"locked": True} if letter else {}))
        if not proc and letter:
            self.dm_done("", tr("它的視窗剛好開了，這封信沒有讀"))
            return
        if not proc:                        # 視窗剛好開了：訊息還沒收下，下一圈交給視窗
            if prompt is not None:
                self.note("relay_refused", tr("它的視窗開了，沒有在背景補那一輪"), light=True, rooms=[room_id])
            return
        os.makedirs(os.path.join(CLAUDE_MEMBERS, "logs"), exist_ok=True)
        with open(os.path.join(CLAUDE_MEMBERS, "logs", self.session + ".jsonl"), "a", encoding="utf-8") as out:
            # 馬上開始寫 stdin，不等下面對核心的呼叫
            run = claude_run.ClaudeRun(proc, text)
            # 起得來才推進游標（起不來這一批留著，下一圈重送）；跑起來之後轉送程式重啟也不會重送；撞到額度上限才倒回
            try:
                for rid, seq in last_seqs(events, room_id).items() if not letter else ():
                    call("POST", "/api/ack", session=self.session, room_id=rid, seq=seq)
                call("POST", "/api/touch", session=self.session)
                self.last_sent = time.time()
                self.sent.append(self.last_sent)
                self.note("turn", tr("背景跑 claude -p（{0}）送了 {1} 則（到 #{2}）", member['account'], len(events), events[-1]['seq']))
            except Exception as error:
                log(self.session, tr("登記那一輪時出錯（那一輪照跑）"), error)
            asked = []                      # 做事途中立刻送進去的那幾則
            threading.Thread(target=self.watch_now, args=(run, asked), daemon=True).start()
            pieces, posted, mark, answered, turn = [], 0, 0, False, f"{proc.pid}-{int(time.time())}"
            for item in run.results():
                new = claude_run.said(item, pieces)
                pieces += new
                if run.open and new:
                    # 這一輪答完了，但還有背景工作在跑（例如剛被移過去的長指令）：私訊的回答先貼，不等那個指令
                    parts = turntext.claude_stream("".join(run.lines[mark:]))
                    if self.dm_done("\n\n".join(new), parts=turntext.with_last(parts, new[-1], run.result_at) if parts else None,
                                    turn=turn, ended=run.result_at, final=False):
                        answered, posted, mark = True, len(pieces), len(run.lines)      # 下一次只貼這之後寫的
            stdout, stderr = "".join(run.lines), run.err
            done = subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)
            try:
                os.remove(os.path.join(CLAUDE_MEMBERS, "running", self.session + ".pid"))
            except OSError:
                pass
            out.write(json.dumps({"at": time.time(), "seq": events[-1]["seq"], "code": done.returncode,
                                  "output": done.stdout[-20000:], "stderr": done.stderr[-5000:]}, ensure_ascii=False) + "\n")
        events = events + self.asked_during(asked)             # 途中送進去的也算這一輪的：撞額度要一起倒回，沒回話要一起代貼
        result, model, refusals = read_claude_output(done.stdout, done.stderr)
        said = str(result.get("result") or "")
        errored = bool(done.returncode or result.get("is_error"))
        blocked = bool(refusals) or (errored and bool(SAFEGUARD_HIT.search(said)))
        before = dict(member)
        if not member["started"] and claude_started(member, self.session):
            member["started"] = True
        ran_56 = any(CLAUDE_56.search(m or "") for m in [model] + [r.get("original_model") for r in refusals])
        if model or refusals:
            # 每一輪照實際跑的模型重記（用別名 opus 開的也看得出來）；換回別的模型、或別名改指到別的版本，下一輪就不再當 5.6。
            # 記下當時的模型設定：room model 換了，上一輪的結果就不算數
            member["is_56"], member["is_56_model"] = ran_56, member.get("model") or ""
        else:
            ran_56 = is_56                  # 讀不到這一輪的模型（沒跑起來）：照開跑前的判斷
        if blocked or member.get("blocked_streak"):
            member["blocked_streak"] = member.get("blocked_streak", 0) + 1 if blocked else 0
        if member != before:
            self.save_member(member)
        self.touch()
        if (done.returncode or result.get("is_error")) and QUOTA_HIT.search(said):
            until = quota_reset(said)
            quota_until(member["account"], until)
            if letter:
                self.dm_done("", tr("它的額度用完了，這封信沒有讀完"))
                return
            self.put_back(room_id, events)
            at = datetime.datetime.fromtimestamp(until).astimezone().strftime("%H:%M")
            self.fail("quota_wait", tr("{0} 的額度用完了，這一批留著，約 {1} 重置後自動補送", member['account'], at), events)
            return
        if blocked:
            switched = [r for r in refusals if r.get("subtype") == "model_refusal_fallback" and r.get("fallback_model")]
            how = (tr("已自動換成 {0} 重跑", switched[-1]['fallback_model']) + (tr("，換了還是被擋") if errored else "")) if switched \
                else tr("沒有換模型")
            if ran_56:
                # 5.6 特別容易被擋：不讓它自己換（--settings 帶 switchModelsOnFlag=false），擋一次就請主持跟 使用者 講
                #
                if errored:
                    self.mark_off_blocked()
                self.safeguard_to_hosts(room_id, events, tr("這一輪被模型的安全過濾擋下（{0}…），{1}", said[:80], how)
                                        + (tr("，已先標下線") if errored else "") + tr("。這是 5.6 的成員"))
            elif member["blocked_streak"] == self.BLOCKED_TO_TELL:
                # 不是 5.6：照 Claude Code 預設，被擋自動換模型重跑；同一個成員連續兩輪被擋（換了重跑也算）才找主持
                #
                if errored:
                    self.mark_off_blocked()
                self.safeguard_to_hosts(room_id, events, tr("連續 {0} 輪被模型的安全過濾擋下"
                                        "（這一輪{1}）", member['blocked_streak'], how) + (tr("，已先標下線") if errored else ""))
            elif errored:
                # 換了也被擋、或沒有能換的模型：照原本的做法標下線、告訴找他的人
                self.mark_off_blocked()
                self.fail("safeguard", tr("這一輪被模型的安全過濾擋下（{0}…），{1}。擋過的對話再送也會被擋，"
                          "已標下線；同一段請開新成員從頭接，答案檔裡已寫的不用重做", said[:80], how), events)
            else:
                self.note("model_fallback", tr("這一輪被模型的安全過濾擋下，{0}（連續第 {1} 輪）", how, member['blocked_streak']))
            if errored:
                self.dm_done("", tr("這一輪被模型的安全過濾擋下，沒有回答。"))
                return
        if done.returncode or result.get("is_error"):
            # 沒有 result 的錯誤（例如 2.1.355 跨帳號續接被拒：subtype=error_during_execution）原因在 errors 陣列，stderr 也有一份
            errors = result.get("errors") if isinstance(result.get("errors"), list) else []
            why = str(result.get("result") or "") or " ".join(str(e) for e in errors) or (done.stderr or "").strip()[-200:]
            if not why:
                why = quota_gone_why(member["account"])     # 沒留下原因時：同一帳號這時額度用完了，多半就是被切掉
            self.fail("failed_after", tr("那一輪沒跑完（{0}）；"
                      "訊息已送過不重送，可用 {1} 接上看", why[:200] or tr('程式被停掉或中斷，沒有留下原因'), claude_member_hint(self.session, member)), events)
            self.dm_done("", tr("這一輪沒跑完。"), turntext.claude_stream("".join(run.lines[mark:])), turn=turn)
            return
        self.reported = None
        log(self.session, tr("那一輪跑完"), tr("{0:.0f} 秒", result.get('duration_ms', 0) / 1000))
        # 背景工作接著又跑一輪時會有好幾段答案：正式交件常在前面那段，代貼要整段一起貼，不能只貼最後一句
        answer = "\n\n".join(pieces)
        # 私訊貼這一輪寫的每一段；代貼進房間的只用最後的輸出（理由在規格「成員對話」）
        parts = turntext.claude_stream("".join(run.lines[mark:]))
        answered = self.dm_done("\n\n".join(pieces[posted:]), parts=turntext.with_last(parts, said) if parts else None, turn=turn) or answered
        events = [e for e in events if not e.get("dm")]
        if not events:
            return
        room_id = events[0].get("room_id") or room_id
        if answered:
            # 房間找它的這一輪中途收到使用者私訊：最後的回答是給使用者的，不能代貼進房間；只告訴找它的人沒等到回話
            self.private_turn(room_id, events)
            return
        self.relay_if_silent(room_id, events, answer, retry=prompt is None)

    def compose(self, room_id, events):
        """這一輪開頭送進去的內容。"""
        return render_claude(call("GET", f"/api/rooms/{room_id}", **{"as": self.session}), self.session, events)

    def touch(self):
        """記一次心跳。核心剛好連不上也不能打斷後面的事（例如交這一輪的回答）。"""
        try:
            call("POST", "/api/touch", session=self.session)
        except Exception as error:
            log(self.session, tr("記錄失敗"), error)

    def asked_during(self, asked):
        """這一輪做到一半才送進去的那幾則。"""
        return asked

    def put_back(self, room_id, events):
        """這一批沒跑成（撞到額度）：放回去，之後重送。"""
        for rid in last_seqs(events, room_id):     # 每間倒回這一批在那間的第一則之前
            first = min(e["seq"] for e in events if (e.get("room_id") or room_id) == rid)
            call("POST", "/api/rewind", session=self.session, room_id=rid, seq=first - 1)

    def launch(self, member, is_56, locked=False):
        """開這一輪的 claude -p，回那個程式；這個對話有視窗開著、或剛要開，就不開、回 None。
        從看有沒有視窗到記下 pid 都鎖著（claude_gate）：小幫手開視窗前看的是那個 pid。"""
        room_cmd = os.path.join(ROOT, "bin", "room")
        # stream-json：結果那一行跟 json 輸出同一個物件，另外看得到「被擋、換模型重跑」的事件（json 輸出沒有）
        # 輸入也用 stream-json：stdin 開著，使用者按「立刻送」時送得進去（見 claude_run.py）
        args = [CLAUDE_BIN, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                "--allowedTools", f"Bash({room_cmd}:*)"]
        if member["mode"]:
            args += ["--permission-mode", member["mode"]]
        alone, alone_env = isolation(self.session, member["cwd"])
        args += alone
        if is_56:
            args += ["--settings", self.NO_MODEL_SWITCH]
        if claude_started(member, self.session):
            args += ["--resume", self.session]
        else:
            args += ["--session-id", self.session]
        if member.get("model"):
            args += ["--model", member["model"]]
        if member.get("effort"):
            args += ["--effort", member["effort"]]
        if locked:
            args += ["--disallowedTools", " ".join(sorted(perms.EDIT_TOOLS | perms.SHELL_TOOLS))]     # 其餘的由 PreToolUse hook 擋
        elif edit_blocked(self.session):
            args += ["--disallowedTools", " ".join(sorted(perms.EDIT_TOOLS))]   # shell 寫檔仍由 PreToolUse hook 擋
        env = dict(os.environ, ROOMS_DISPATCHED="1", **alone_env)
        remember_claude_home(self.session, member["home"])
        env.pop("CLAUDE_CONFIG_DIR", None)
        if os.path.realpath(member["home"]) != os.path.realpath(os.path.expanduser("~/.claude")):
            env["CLAUDE_CONFIG_DIR"] = member["home"]     # 預設帳號不設：設了它會改到那個資料夾裡找 .claude.json
        from rooms import quota
        token = quota.claude_token(member["home"])
        if token:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = token          # 長效 token：登入檔過期也照樣跑
        else:
            env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        with claude_gate(self.session):
            if window_alive(self.session) or window_coming(self.session) or os.path.exists(open_after_path(self.session)):
                return None
            if claude_started(member, self.session):
                # 接著上一輪之前，跟開視窗走同一道 prepare：紀錄的帳號原地改成這一輪要用的帳號。
                # 使用者可能用帳號選單在別的帳號開過它的視窗，紀錄的 owner 就是那個帳號；不改的話這一輪是跨帳號續接，
                # Claude Code 2.1.341 起會停下來問，背景沒有人能按
                found = claude_transcript_path(self.session)
                if found:
                    prepare_resume(found[0], member["home"], self.session)
            # 訊息從 stdin 送：第一次叫醒會帶整段房間歷史，放在參數裡會超過系統上限（Argument list too long）。
            # 自己一個 session：轉送程式重啟（systemd 只停主程式）時不會被一起砍掉
            proc = subprocess.Popen(args, cwd=member["cwd"], env=env, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
            running = os.path.join(CLAUDE_MEMBERS, "running", self.session + ".pid")
            os.makedirs(os.path.dirname(running), exist_ok=True)
            with open(running, "w") as fh:
                fh.write(str(proc.pid))
        return proc

    def watch_now(self, run, asked):
        """這一輪在跑的時候等使用者按「立刻送」：按了就把還沒送到的訊息當場送進去，記進 asked。"""
        while not run.ended.is_set():
            began = time.time()
            try:
                got = call("GET", "/api/listen", session=self.session, wait=20, triggers_only=1, now_only=1, consume=0, heartbeat=0)
                if got.get("now") and got.get("events") and not run.ended.is_set():
                    self.push_now(run, got, asked)
            except Exception as error:
                log(self.session, tr("立刻送出錯"), error)
            if time.time() - began < 1:         # 核心沒在等就回來（連不上、舊版）：別空轉
                run.ended.wait(1)

    def push_now(self, run, got, asked):
        self.now = True
        if not run.open:
            self.not_now(tr("它這一輪正在收尾，插不進去；做完就送"))
            return
        room_id, events = batch_of(got)
        if is_dm(events):
            text = render_dm(events)
        else:                                   # 房間規則這一輪開頭給過了，只送新的訊息（跟 PostToolUse 插話一樣）
            from rooms.cli import line_for, room_names
            names = room_names(call("GET", "/api/overview"))
            text = tr("房間的新訊息：\n") + "\n".join(line_for(e, names, self.session, here=room_id) for e in events)
        # 先推游標再送：指令一被移到背景，它的 PostToolUse hook 馬上會來收，晚一步就會收到兩次
        marks = last_seqs(events, room_id)
        for rid, seq in marks.items():
            call("POST", "/api/ack", session=self.session, room_id=rid, seq=seq)
        asked += events
        if not run.send_now(text):
            asked[:] = [e for e in asked if e not in events]
            for rid in marks:                   # 剛好結束了：倒回去，下一輪照常送
                first = min(e["seq"] for e in events if (e.get("room_id") or room_id) == rid)
                call("POST", "/api/rewind", session=self.session, room_id=rid, seq=first - 1)
            return
        self.now = False
        self.note("steer", tr("立刻送進正在跑的那一輪：{0} 則（到 #{1}）", len(events), events[-1]["seq"]))

    def dm_done(self, text, why="", parts=None, turn="", ended=None, final=True):
        """這一輪結束了：有使用者私訊在等就貼進對話頻道，沒有就標成背景貼（核心看紀錄決定）；回有沒有回答到使用者，背景不算。
        final：False 是背景工作還在跑、之後會再交一次，背景的等到那時一起貼。
        parts：這一輪寫的每一段文字（turntext），沒有就貼 text。
        turn：這次跑的編號。它答完私訊後背景工作又帶出一段，同一個編號的也會貼。
        ended：這段答案什麼時候出來的，之後才送進去的私訊不是它回答的。"""
        for wait in (0, 2, 5, 10, 20):
            time.sleep(wait)
            try:
                return bool(call("POST", "/api/dm/answer", session=self.session, text=text, why=why, parts=parts or None,
                                 turn=turn, ended=ended, final=final).get("posted"))
            except Exception as error:
                log(self.session, tr("交私訊的回答失敗"), error)
        return False

    def awaits_reply(self, event):
        """這則叫醒他，而且發的人在等他回話。叫醒不等於在問他，這幾種叫醒了也沒有人在等：
        判官順帶讓他知道的（fyi）、房間代貼的（stand_in，是在回答他）、房間通知他有人送不到的（delivery）、叫醒檢查（wake_check）。
        代貼和「沒回話」的通知只看這裡：算錯會叫醒沒在等的人，他也沒話要說，又被代貼回來，兩邊一直互相叫醒。"""
        return (self.session in (event.get("wake") or ()) and self.session not in (event.get("fyi") or ())
                and not event.get("stand_in") and event.get("type") != "delivery" and not event.get("wake_check"))

    def asked_in(self, room_id, events):
        """這一批是哪幾間有人在等他回話：{房號: 那間的事件}。主持人在別間時，叫他的那間跟他人在的那間（room_id）不是同一間。"""
        rooms = {}
        for e in events:
            rooms.setdefault(e.get("room_id") or room_id, []).append(e)
        if not any(self.session in e.get("wake", ()) for e in events):
            return {room_id: events}
        return {rid: es for rid, es in rooms.items() if any(self.awaits_reply(e) for e in es)}

    def silent_in(self, room_id, events):
        """在等他回話的那幾間裡，他這一輪沒說過話的。每間各看各的：在所在的那間說過話，不算回了別間。"""
        silent = {}
        for rid, es in self.asked_in(room_id, events).items():
            try:
                after = call("GET", f"/api/rooms/{rid}/history", since=last_seqs(es, rid)[rid], limit=500, **{"as": self.session})
                if not any(e.get("from") == self.session and e.get("type") == "post" for e in after):
                    silent[rid] = es
            except Exception as error:
                log(self.session, tr("看不到它有沒有在房裡回話"), rid, error)
        return silent

    def private_turn(self, room_id, events):
        silent = [e for es in self.silent_in(room_id, events).values() for e in es if self.awaits_reply(e)]
        if silent:
            self.fail("no_reply", tr("這一輪中途 {0} 也在跟它一對一對話，最後的回答給了他，沒在房裡回話；要的話再找它一次", USER_NAME), silent)

    # 5.6 的背景成員被安全過濾擋下時不讓 Claude Code 自己換模型（-p 沒設這個鍵就會換模型重跑，房間看起來像正常完成）
    NO_MODEL_SWITCH = json.dumps({"switchModelsOnFlag": False})
    BLOCKED_TO_TELL = 2         # 不是 5.6 的成員連續被擋幾輪才找主持

    def mark_off_blocked(self):
        # 擋過的對話再送多半還是被擋：先標下線，不再對它重送、白白多燒一輪；主持可以 on 叫回
        try:
            call("POST", "/api/off", session=self.session, on=1, reason=tr("被安全過濾擋下"), **{"as": self.session})
        except Exception as error:
            log(self.session, tr("標下線失敗"), error)

    def safeguard_to_hosts(self, room_id, events, what):
        """被安全過濾擋下：亮燈，並叫醒這批訊息所在房間的主持（主持再去問 使用者 怎麼辦）。同一批只通知一次。"""
        key = ("safeguard", events[-1]["seq"])
        if self.reported == key:
            return
        self.reported = key
        rooms = list(dict.fromkeys([e["room_id"] for e in events if e.get("room_id") and self.session in e.get("wake", ())]
                                   or [room_id]))
        hosts = []
        for rid in rooms:
            try:
                host = call("GET", f"/api/rooms/{rid}", **{"as": self.session}).get("owner")
            except Exception as error:
                log(self.session, tr("找不到主持"), rid, error)
                continue
            if host and host != self.session and host not in hosts:
                hosts.append(host)
        self.note("safeguard", tr("{0}。主持請跟 {1} 講，問他怎麼辦；標了下線的可用 room on 叫回，或照他說的另外安排", what, USER_NAME),
                  light=True, notify=hosts, rooms=rooms)

    RELAY_CLIP = 3000

    def relay_if_silent(self, room_id, events, said, retry=True):
        """這一輪一句都沒在房裡說：把它最後的輸出代貼進房間，叫醒找它的人。

        背景成員最後寫的話只在它自己的輸出裡，房間看不到；它忘了 say、或以為「等一下會被叫醒」時，
        找它的人會一直等（2026-12-15 R40 物資補帳：改完說「測試跑完房間會叫醒我」就結束，升級沒收到）。
        不靠規則文字提醒它，由程式看這一輪有沒有發言。
        只代貼給在等他回話的人（awaits_reply）；一個都沒有就不貼，輸出留在它的紀錄檔。
        貼回叫他的那間；一批跨好幾間就各間各貼一則、各 @ 那間找他的人：只貼一間，另一間的人照樣一直等。"""
        if not said.strip():
            return
        text = said.strip()
        if len(text) > self.RELAY_CLIP:
            text = text[:self.RELAY_CLIP] + tr("…（全文在 {0}）", os.path.join(CLAUDE_MEMBERS, 'logs', self.session + '.jsonl'))
        if not self.asked_in(room_id, events):
            self.note("relay_skipped", tr("這一輪沒有人在等它回話（只是順帶讓它知道，或是房間代貼、通知的），最後的輸出不代貼"))
            return
        silent = self.silent_in(room_id, events)
        if not silent:
            return
        try:
            names = {a["session"]: a["name"] for a in call("GET", "/api/overview")["agents"]}
        except Exception as error:
            log(self.session, tr("代貼最後的輸出失敗"), error)
            return
        refused = {}                        # {房號: (原因, 找他的人)}
        for rid, es in silent.items():
            askers = []
            for e in es:
                if self.awaits_reply(e) and e.get("from") != self.session:
                    who = USER_NAME if e.get("from") == USER else names.get(e.get("from"))
                    if who and who not in askers:
                        askers.append(who)
            head = tr("（這一輪結束時沒在房裡回話，以下是它最後的輸出，由房間代貼）")
            try:
                call("POST", f"/api/rooms/{rid}/post", text=" ".join(f"@{n}" for n in askers) + f" {head}\n{text}",
                     stand_in=True, **{"as": self.session})
                self.note("relayed", tr("這一輪沒在房裡回話，最後的輸出已代貼進 {0}", rid))
            except Refused as error:
                refused[rid] = (error, tr("、").join(askers) or tr("找你的人"))
            except Exception as error:      # 一間貼不了，其他間照貼
                log(self.session, tr("代貼最後的輸出失敗"), rid, error)
        if not refused:
            return
        # 房間明確不收（例如判官擋下）：代貼的人改不了內容，交回它自己照原因改寫再說。只補一輪（幾間都不收也是一輪），免得來回打轉
        why = tr("；").join(tr("{0}：{1}", rid, error) for rid, (error, _) in refused.items())
        if not retry:
            self.note("relay_refused", tr("代貼被房間拒收，補的那一輪也沒在房裡回話：{0}", why), light=True, rooms=list(refused))
            return
        self.note("relay_refused", tr("代貼被房間拒收，交回它自己改寫：{0}", why))
        to = tr("、").join(tr("{0}（{1}--room {2}）", who, '' if rid == room_id else tr('不是你所在的房，要帶 '), rid) for rid, (_, who) in refused.items())
        self.turn(room_id, [e for rid in refused for e in silent[rid]], prompt=(
            tr("（房間通知）你這一輪結束時沒在房裡回話，房間想代貼你最後的輸出，但房間沒有收：{0}\n"
            "請照這個原因改寫，自己用 room say 回給 {1}。", why, to)))


class ClaudeWorker(HeadlessClaudeWorker):
    """替使用者自己開的 Claude 對話盯著：視窗開著就什麼都不做（hook 會處理）。視窗關了的時候，房間有人找它就開視窗接回；
    使用者的私訊在背景跑一輪（跟背景成員同一套 turn），回答貼回私訊，不開視窗。"""

    def __init__(self, session):
        super().__init__(session)
        self.seen = {}            # 背景跑過的那幾輪看到的（模型是不是 5.6、連續被擋幾次）

    def member(self):
        """設定照開視窗用的那一套：上次的帳號、開始時的資料夾、那個帳號的權限模式，模型不指定。
        不寫進成員設定檔：寫了它就變成背景成員，之後房間找它也不開視窗了。"""
        _, cwd, mode, home, _ = claude_transcript(self.session)
        return {"account": claude_account(home), "home": home, "cwd": cwd if os.path.isdir(cwd) else os.path.expanduser("~"),
                "mode": mode, "started": True, **self.seen}

    def save_member(self, member):
        self.seen = {k: member[k] for k in ("is_56", "is_56_model", "blocked_streak") if k in member}

    def private(self, got, room_id, events):
        """使用者的私訊、它沒有視窗開著：在背景跑一輪。"""
        self.now = bool(got.get("now"))
        if os.path.exists(open_after_path(self.session)):
            self.hold(5)                        # 上一輪做完正要開視窗（使用者按的）：等它開
            return
        if self.window_first():
            return
        if not claude_transcript_path(self.session):
            # 不在這台的紀錄裡（例如 Windows 桌面版）：它那邊的 hook 會收；一直沒收就說原因，不讓使用者空等
            if time.time() - datetime.datetime.fromisoformat(events[-1]["at"]).timestamp() > HOOK_GRACE:
                self.fail("not_found", tr("這台電腦上找不到這個對話的紀錄（可能是 Windows 桌面版或別台電腦的），"
                                          "沒辦法在背景跑；訊息留著，在它自己的視窗打一句話就會收到"), events)
            self.hold(60)
            return
        account = claude_account(claude_home_for(self.session) or CLAUDE_HOME)
        if self.out_of_quota(account):
            return
        from rooms.cli import mark_woke
        mark_woke(self.session)                 # 這一輪也會更新 acc 的 last_seen：記下來，才不會當成使用者在打字
        self.turn(room_id, events)
        if quota_until(account) > time.time():
            quota_woken(self.session, time.time())      # 這一輪撞到額度：私訊自己會補送，不用房間再叫醒它（quota_wake）

    def quota_wake(self, now=None):
        """它停在額度用完、重置時間過了、沒有人再找它：房間代它 @ 自己一次，用原本的叫醒方式接回去。
        視窗開著由 hook 送進去，視窗關了照 @自己 的規則開視窗。同一次撞到只叫一次。"""
        now = now or time.time()
        stuck = quota_stuck(self.session)
        if not stuck or now < stuck[1] or quota_woken(self.session) >= stuck[0]:
            return False
        hit, reset = stuck
        me = next((a for a in call("GET", "/api/overview")["agents"] if a["session"] == self.session), None)
        if not me or not me.get("room_id") or me.get("off"):
            return False                            # 不在房裡、或使用者標了下線：不吵它
        quota_woken(self.session, hit)
        hm = lambda t: time.strftime("%H:%M", time.localtime(t))
        text = (tr("@{0} （房間代發）額度已經重置（{1}）。你在 {2} 撞到額度上限停下來，"
                "那之後房間送來的訊息可能沒處理到：先 room read 看 {3} 之後的紀錄，再接著做停下來前手上的工作。", me['name'], hm(reset - 60), hm(hit), hm(hit)))
        call("POST", f"/api/rooms/{me['room_id']}/post", text=text, **{"as": self.session})
        self.note("quota_wake", tr("額度在 {0} 重置，叫醒它接著做（{1} 撞到上限）", hm(reset - 60), hm(hit)))
        return True

    def run(self):
        self.self_tries = {}
        opened_seq, opened = reopened(self.session)
        quota_checked = 0.0
        while not self.stop:
            try:
                if time.time() - quota_checked > 60:
                    quota_checked = time.time()
                    self.quota_wake()
                got = call("GET", "/api/listen", session=self.session, wait=30, triggers_only=1,
                           consume=0, heartbeat=0)
                if not got["events"] or self.stop:
                    continue
                seq, at = reopened(self.session)
                if at > opened:                     # 使用者按「對話」剛開過視窗：等它起來，不再開一個
                    opened_seq, opened = seq, at
                if claude_running(self.session):
                    self.now = bool(got.get("now"))
                    if self.now:
                        self.not_now(tr("它這一輪是房間的轉送程式重啟前開的，插不進去；這一輪做完就送"))
                    self.hold(15)               # 轉送程式重啟前在背景開的那一輪還在跑
                    continue
                if claude_alive(self.session):
                    if self.type_in(got):
                        continue
                    # 開著：平常由 Stop／PostToolUse hook 送，這裡不插手。但 hook 等到 timeout 會被 Claude Code 結束
                    # （舊設定一天），之後視窗開著也叫不醒：閒著、訊息擺超過 HOOK_GRACE、又沒有 hook 在等，就亮燈說送不到
                    events = calls_for(self.session, got["events"])
                    if events and not hook_waiting(self.session) and claude_idle(self.session) \
                            and time.time() - datetime.datetime.fromisoformat(events[0]["at"]).timestamp() > HOOK_GRACE:
                        self.fail("hook_gone", tr("視窗開著，但沒有在等房間的訊息（上一輪被按停，或 hook 等太久被 Claude Code 收掉）；"
                                  "在那個視窗打一句話就會接上，訊息留著"), events)
                        self.hold(60)
                        continue
                    self.hold(self.window_poll(got))
                    continue
                room_id, private = batch_of(got)
                if is_dm(private):
                    self.private(got, room_id, private)
                    continue
                events = calls_for(self.session, got["events"])
                if not events:
                    time.sleep(15)              # 沒有人真的在找他（只是進房、換主持這類事件，或很久以前的）：不開視窗
                    continue
                if time.time() - opened < REOPEN_GAP:
                    time.sleep(15)
                    continue
                if same_batch(events, opened):
                    # 同一批已經開過一次視窗，沒接起來（被關掉、或沒按確認）：不再一直開，等有新的事再說。
                    # 例外：@自己（背景排程跑完叫醒自己）每 5 分鐘再試，總共試 3 次
                    selfish = any(e.get("self_call") and e.get("from") == self.session for e in events)
                    tries = self.self_tries.get(opened_seq, 1)
                    if not (selfish and tries < SELF_TRIES and time.time() - opened >= SELF_RETRY):
                        why = tr("叫醒自己試了 {0} 次都沒接起來，不再送", tries) if selfish and tries >= SELF_TRIES else \
                            tr("開過視窗接回對話，但它沒有接起來（視窗被關掉、或停在確認畫面）；訊息留著，有新的事再開")
                        if not selfish or tries >= SELF_TRIES:
                            self.fail("reopen_failed", why, events)
                        time.sleep(60)
                        continue
                    self.self_tries[opened_seq] = tries + 1
                found = claude_transcript(self.session)
                if not found:
                    time.sleep(60)              # 不在這台的紀錄裡（例如 Windows 桌面版）：交給它那邊的 hook
                    continue
                name = next((a["name"] for a in call("GET", "/api/overview")["agents"] if a["session"] == self.session), self.session[:8])
                why = open_claude(self.session, name, found[1], found[2], found[3])
                if why:
                    self.fail("desktop_closed", tr("視窗關了，{0}；訊息留著", why), events)
                    time.sleep(BACKOFF["desktop_closed"])
                    continue
                opened, opened_seq = time.time(), events[-1]["seq"]
                reopened(self.session, opened_seq)
                self.reported = None
                self.note("reopen", tr("視窗關了，開新視窗接回這個對話（{0} 則等著）", len(events)))
            except Exception as error:
                log(self.session, tr("Claude 盯著時出錯"), error)
                time.sleep(BACKOFF["error"])


def render_claude(room, session, events):
    """送進背景 Claude 的內容：房間規則（它沒有房間 hook，用命令列跟房間說話）＋這一批訊息。"""
    from rooms.cli import contact_lines, notice_lines
    overview = call("GET", "/api/overview", **{"as": session})
    notices = notice_lines(overview) + contact_lines(overview, session)
    if is_dm(events):
        return render_dm(events, notices)
    from rooms.cli import RULES, commit_line, line_for, maintainer_line, room_names, scope_line, tools_text
    me = next((m for m in room["members"] if m["session"] == session), {"name": session[:8]})
    rules = tr(RULES).format(user=USER_NAME, user_id=USER, owner_label=owner_label(), room=room["name"], room_id=room["room_id"],
                         name=me["name"], owner=room["owner_name"], session=session,
                         room_cmd=os.path.join(ROOT, "bin", "room"), maintainer_line=maintainer_line(overview),
                         commit_line=commit_line(session), scope_line=scope_line(overview, session, room))
    tools = tools_text(overview, [room["room_id"]])
    projects = room_projects(room["room_id"], session)
    names = room_names(overview, room)
    lines = [line_for(e, names, session, here=room["room_id"]) for e in events]
    return (rules + tr("\n- 你在背景跑、沒有視窗：回話一律用上面的 say 指令，直接寫在這裡的文字沒有人看得到。")
            + "".join(f"\n\n{line}" for line in notices)
            + (f"\n\n{tools}" if tools else "") + (f"\n\n{projects}" if projects else "")
            + tr("\n\n房間的新訊息：\n") + "\n".join(lines))


HINT_EVERY = 120          # 每隔幾秒看一次有沒有新下線、還沒判過的對話


def _tail_lines(path, size=200000):
    with open(path, "rb") as fh:
        fh.seek(0, 2)
        start = max(0, fh.tell() - size)
        fh.seek(start)
        lines = fh.read().decode("utf-8", "replace").splitlines()
    return lines[1:] if start else lines            # 從中間切進去的第一行不完整


def last_words(session, kind):
    """對話最後一段 agent 自己說的話（Codex 的 rollout、Claude 的 transcript）；找不到回空字串。"""
    if kind == "codex":
        roots = {WSL_SESSIONS, DESKTOP_SESSIONS} | {os.path.join(h, "sessions") for h in ACCOUNTS}
        files = [f for r in roots for f in glob.glob(os.path.join(r, "*", "*", "*", f"*{session}*.jsonl"))]
    else:
        homes = {CLAUDE_HOME} | set(CLAUDE_NAMES.values())
        files = [f for h in homes for f in glob.glob(os.path.join(h, "projects", "*", session + ".jsonl"))]
    text = ""
    for path in files[:1]:
        for line in _tail_lines(path):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            p = row.get("payload") or {}
            if p.get("type") == "message" and p.get("role") == "assistant":
                text = " ".join(c.get("text", "") for c in p.get("content", []) if c.get("type") == "output_text") or text
            elif row.get("type") == "assistant":
                content = (row.get("message") or {}).get("content") or []
                text = " ".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text") or text
    return " ".join(text.split())[-400:]


def own_objective(session):
    """acc 記的這個對話自己的目標（沒有現行的就拿最後一個，附狀態）。"""
    from rooms.cli import acc_session, eval_list
    info = acc_session(session)
    if info.get("objective"):
        return tr("{0}（{1}）", info['objective'], info.get('status') or tr('進行中'))
    history = eval_list(info.get("history"))
    if history:
        last = history[-1]
        return tr("{0}（{1}）", last.get('objective', ''), last.get('status') or last.get('result') or tr('已結束'))
    return ""


def _env_int(name, default=None):
    try:
        return int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


CONTEXT_WARN = _env_int("ROOMS_CONTEXT_WARN", 70)        # 核心沒設「幾 % 提醒」時的預設
CLAUDE_CONTEXT = _env_int("ROOMS_CLAUDE_CONTEXT")        # 設了＝核心沒設「怎麼算」時當固定分母；沒設＝自動
DEFAULT_WINDOW = 200_000
def context_config(stored=None):
    """核心存的「上下文怎麼算」（使用者層級，手機和電腦共用）加上環境變數的預設 → {mode, window, warn}。"""
    stored = stored or {}
    mode = stored.get("mode") or ("fixed" if CLAUDE_CONTEXT else "auto")
    window = stored.get("window") or CLAUDE_CONTEXT or DEFAULT_WINDOW
    warn = stored.get("warn") or CONTEXT_WARN
    return {"mode": mode, "window": int(window), "warn": int(warn)}


def account_compact_window(home):
    """這個帳號資料夾自己的 settings.json 的 autoCompactWindow；沒有或不是正整數回 None。"""
    try:
        with open(os.path.join(home, "settings.json"), encoding="utf-8") as fh:
            value = json.load(fh).get("autoCompactWindow")
    except (OSError, ValueError, AttributeError):
        return None
    return value if type(value) is int and value > 0 else None


def model_window(model):
    """只認模型名自己寫明的：帶 [1m] 就是 100 萬。其他型號不猜：Claude Code 沒設 autoCompactWindow 時，
    同一個版本、同一個型號連跑 /context 也會一次 40 萬、一次 100 萬（2026-12-22 實測），沒有固定的表可以查。"""
    return 1_000_000 if "[1m]" in (model or "") else None


def fmt_tokens(n):
    from rooms.core import _tokens_wan
    return _tokens_wan(n)


def ended_on_api_error(session):
    """這個 Claude 視窗的上一輪是 API 出錯結束的嗎（Claude Code 在紀錄裡把那則回應標成 isApiErrorMessage）。
    之後使用者又打了字就不算：那一輪已經被他接上了。讀不到紀錄回 False。"""
    found = claude_transcript_path(session)
    for row in reversed(_tail_rows(found[0]) if found else []):
        if row.get("type") == "assistant":
            return bool(row.get("isApiErrorMessage"))
        if row.get("type") == "user" and not row.get("isMeta"):
            content = (row.get("message") or {}).get("content")
            if isinstance(content, str) or any(isinstance(b, dict) and b.get("type") == "text" for b in content or []):
                return False
    return False


def _tail_rows(path, size=400_000):
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - size))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def context_usage(session, kind, cfg=None):
    """這個成員最近一次呼叫用掉多少上下文：{"pct", "used", "window"}；讀不到回 None。
    Codex：rollout 最後一則 token_count 的 last_token_usage.input_tokens／model_context_window。
    Claude：對話紀錄最後一則回應的輸入（含快取）。分母：設成固定就用固定的；自動就依序取
    帳號資料夾（隔離的成員是工作資料夾的 .claude）settings.json 的 autoCompactWindow → 模型名帶 [1m]（100 萬）→ 20 萬（用量已超過就至少當成 100 萬）。"""
    cfg = cfg or context_config()
    if kind == "codex":
        found = glob.glob(os.path.join(WSL_SESSIONS, "*", "*", "*", f"*{session}*.jsonl"))
        for row in reversed(_tail_rows(found[0]) if found else []):
            info = (row.get("payload") or {}).get("info") if (row.get("payload") or {}).get("type") == "token_count" else None
            if info and info.get("model_context_window") and info.get("last_token_usage"):
                used, window = info["last_token_usage"]["input_tokens"], info["model_context_window"]
                return {"pct": 100 * used / window, "used": used, "window": window}
        return None
    found = claude_transcript_path(session)
    for row in reversed(_tail_rows(found[0]) if found else []):
        msg = row.get("message") or {}
        usage = msg.get("usage") if row.get("type") == "assistant" and msg.get("model") != "<synthetic>" else None   # 額度用完那種假回應不算
        if usage:
            used = usage.get("input_tokens", 0) + usage.get("cache_creation_input_tokens", 0) + usage.get("cache_read_input_tokens", 0)
            if cfg["mode"] == "fixed":
                window = cfg["window"]
            else:
                member = claude_member(session) or {}       # 隔離的成員不載入帳號的設定，看它工作資料夾的
                window = (account_compact_window(os.path.join(member["cwd"], ".claude") if member.get("isolated") else found[1]) or model_window(msg.get("model")) or DEFAULT_WINDOW)
                if used > window:
                    window = max(window, 1_000_000)
            return {"pct": 100 * used / window, "used": used, "window": window}
    return None


def context_used(session, kind, cfg=None):
    """context_usage 的百分比（讀不到回 None）。"""
    got = context_usage(session, kind, cfg)
    return got["pct"] if got else None


def context_scan():
    """量一遍房間開的成員，用到提醒門檻就請核心提醒他房間的負責人（核心那邊每個成員只提醒一次）。"""
    members = {Path(f).stem: "codex" for f in glob.glob(os.path.join(CODEX_MEMBERS, "*.json"))}
    members.update({Path(f).stem: "claude" for f in glob.glob(os.path.join(CLAUDE_MEMBERS, "*.json"))
                    if Path(f).stem != "quota"})
    try:
        cfg = context_config(call("GET", "/api/settings/context"))
    except (Refused, RuntimeError):        # 核心還沒有這個設定（舊版）就用環境變數的預設
        cfg = context_config()
    for a in call("GET", "/api/overview")["agents"]:
        kind = members.get(a["session"])
        if not kind or not a.get("room_id") or a.get("off"):
            continue
        use = context_usage(a["session"], kind, cfg)
        if use is not None and use["pct"] >= cfg["warn"]:
            got = call("POST", "/api/context_alert", session=a["session"], percent=round(use["pct"]),
                       used=use["used"], window=use["window"], mode=cfg["mode"], warn=cfg["warn"])
            if got:
                log(a["session"], tr("上下文快滿，提醒負責人換人"), tr("{0:.0f}%（{1}／{2}）", use['pct'], fmt_tokens(use['used']), fmt_tokens(use['window'])))


def context_loop():
    """房間開的成員（背景跑的）上下文快滿時，提醒他房間的負責人開新成員接著做。"""
    while True:
        try:
            context_scan()
        except Exception as error:
            log("context", tr("量上下文時出錯"), error)
        time.sleep(120)


def worktree_scan():
    """開在獨立副本的成員被收了（下線，或移出所有房間），副本還有沒合的東西：請核心提醒他房間的負責人。
    每收一次只提醒一次（記在副本的紀錄裡）；從畫面、指令、它自己收的都看得到，所以放在這裡，不放在各個入口。"""
    recs = worktree.active()
    if not recs:
        return
    agents = {a["session"]: a for a in call("GET", "/api/overview")["agents"]}
    for rec in recs:
        a = agents.get(rec["session"])
        if not a:
            continue
        if a.get("room_id") and a["room_id"] != rec.get("room_id"):
            rec = worktree.update(rec["session"], room_id=a["room_id"]) or rec     # 換了房：之後要提醒的是現在這間的負責人
        key = worktree.taken_key(a)
        if not key and rec.get("told"):
            worktree.update(rec["session"], told="")    # 叫回來了：下次再被收要重新提醒
        if not key or rec.get("told") == key or not rec.get("room_id") or in_turn(rec["session"]):
            continue
        try:
            left = worktree.pending(rec)
            if left["commits"] or left["files"]:
                call("POST", "/api/worktree_alert", session=rec["session"], room_id=rec["room_id"], folder=rec["path"],
                     branch=rec["branch"], **left)
                log(rec["session"], tr("被收了但獨立副本還有沒合的東西，提醒負責人"), rec["path"])
        except (RuntimeError, OSError) as error:
            log(rec["session"], tr("看獨立副本時出錯"), error)
            continue
        worktree.update(rec["session"], told=key)


def worktree_loop():
    while True:
        try:
            worktree_scan()
        except Exception as error:
            log("worktree", tr("看獨立副本時出錯"), error)
        time.sleep(60)


WAKE_EVERY = 30      # 幾秒問一次核心：常駐的叫醒檢查到時間了沒


_park_log = {"path": "", "pos": 0, "why": {}}


def park_reasons():
    """acc 的擱置理由只寫在它的 events.jsonl（十幾 MB、可能在 Windows 那邊的磁碟）：接著上次讀到的地方讀。{(session, oid): 理由}。"""
    path = os.path.join(os.path.dirname(os.path.dirname(ACC_SESSIONS)), "events.jsonl")
    try:
        if _park_log["path"] != path or os.path.getsize(path) < _park_log["pos"]:
            _park_log.update(path=path, pos=0, why={})
        with open(path, "rb", buffering=4 << 20) as fh:      # Windows 磁碟每讀一次都很慢：一次讀一大塊
            fh.seek(_park_log["pos"])
            for line in fh:
                if not line.endswith(b"\n"):
                    break                          # 還沒寫完的那行下次再讀
                _park_log["pos"] += len(line)
                if b"objective.parked" not in line:
                    continue
                try:
                    row = json.loads(line)
                    if row["type"] == "objective.parked":
                        _park_log["why"][(row["session_id"], row["oid"])] = str(row.get("reason") or "")
                except (ValueError, KeyError, TypeError):
                    continue
    except OSError:
        pass
    return _park_log["why"]


def acc_goals(session):
    """acc 裡這個對話進行中的 Objective（{id, text, since}，沒有是 None）和擱置的（[{id, label, text, since}]）。這台沒裝 acc 就都沒有。"""
    from rooms.cli import eval_list

    def when(text):
        try:
            return datetime.datetime.fromisoformat(text).timestamp()
        except (TypeError, ValueError):
            return 0
    try:
        with open(os.path.join(ACC_SESSIONS, session + ".json"), encoding="utf-8") as fh:
            info = json.load(fh)
        text = str(info.get("objective") or "").strip() if info.get("status") == "active" else ""
        parked = [{"id": str(p.get("oid") or ""), "label": f"P{n}", "text": str(p["objective"]).strip(), "since": when(p.get("parked_at"))}
                  for n, p in enumerate(eval_list(info.get("parked")), 1) if p.get("objective")]
    except (OSError, ValueError, SyntaxError, AttributeError, TypeError):
        return None, []
    return {"id": str(info.get("oid") or ""), "text": text, "since": when(info.get("started"))} if text else None, parked


def last_output(session, before=None):
    """這個對話的紀錄檔最後一筆往來（回應、工具、收到的訊息）的時間；找不到回 0。
    不看檔案的修改時間：帳號紀錄清理會改寫閒置的檔，看起來像剛有輸出。before：只看這個時間以前的。"""
    from rooms import doing
    found = doing.record_of(session)
    if not found:
        return 0
    kinds = ("assistant", "user") if found[1] == "claude" else ("response_item", "event_msg")
    try:
        for line in doing.lines_back(found[0]):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            at = doing.epoch(row.get("timestamp")) if isinstance(row, dict) and row.get("type") in kinds else None
            if at and (before is None or at < before):
                return at
    except OSError:
        pass
    return 0


def last_typed(session):
    """使用者最後一次直接在這個對話的視窗打字的時間；找不到回 0。房間送進去的、別的對話轉來的、工具結果都不算。"""
    from rooms import doing
    from rooms.core import Core
    found = doing.record_of(session)
    if not found:
        return 0
    try:
        for line in doing.lines_back(found[0], 2 * 1024 * 1024):
            if b'"user' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            if found[1] == "claude":
                if row.get("type") != "user" or row.get("isMeta") or row.get("isSidechain") or row.get("isCompactSummary"):
                    continue
                text = (row.get("message") or {}).get("content")
                if isinstance(text, list):
                    text = "\n".join(str(b.get("text") or "") for b in text if isinstance(b, dict) and b.get("type") == "text")
            else:
                p = row.get("payload") or {}
                text = p.get("message") if p.get("type") == "user_message" else ""
            # 角括號開頭的是程式寫的（背景工作通知、指令輸出……），不是他打的字
            if isinstance(text, str) and text.strip() and not text.lstrip().startswith("<") and not Core._relayed(text):
                return doing.epoch(row.get("timestamp")) or 0
    except OSError:
        pass
    return 0


def quota_wait(session, kind, home_quota):
    """這個對話在等額度重置就回重置時間（不知道確切時間就回一小時後），沒在等回 0。home_quota：同一輪裡各 Codex 帳號查過的結果。"""
    now = time.time()
    if kind == "claude":
        stuck = quota_stuck(session)
        until = max(stuck[1] if stuck else 0, quota_until((claude_member(session) or {}).get("account", "")) or 0)
        return until if until > now else 0
    home = codex_member(session).get("home") or _seen_home(session)
    if not home:
        return 0
    if home not in home_quota:
        home_quota[home] = _has_quota(home)
    return 0 if home_quota[home] else now + 3600


def wake_facts(sessions, look, agents, teams=None, passive=None):
    """核心的叫醒檢查要、只有這台看得到的：{session: {running, last, typed, quota, objective, parked}}，只被順帶通知的另帶 active（那之前的最後動靜）。這台沒有紀錄檔的對話不列（在別台）。
    先一起讀完 acc（很小，但可能在 Windows 那邊的磁碟，一個一個讀很慢），有 Objective 的和 look 裡的才去翻紀錄檔。"""
    from concurrent.futures import ThreadPoolExecutor
    from rooms import doing
    with ThreadPoolExecutor(8) as pool:
        read = dict(zip(sessions, pool.map(acc_goals, sessions)))
    goals = {s: goal for s, (goal, _) in read.items()}
    why = park_reasons() if any(parked for _, parked in read.values()) else {}
    look = set(look).union(*(team for sid, team in (teams or {}).items() if goals.get(sid)))      # 負責人的 Objective 也要看他派出去的人
    kinds, facts, home_quota, background = {a["session"]: a.get("kind") for a in agents}, {}, {}, running_sessions()
    for session in sessions:
        goal = goals[session]
        parked = [dict(p, reason=why.get((session, p["id"]), "")) for p in read[session][1]]
        if parked:                          # 擱置本身就是沒人在做，不用翻紀錄檔
            facts[session] = {"parked": parked}
        if not goal and session not in look:
            continue
        try:
            last = last_output(session)
            running = session in background or bool(last) and doing.busy(session)["running"]
            if not (last or running or goal):
                continue
            facts[session] = {"running": running, "last": last, "objective": goal, "typed": last_typed(session), "parked": parked,
                              "quota": 0 if running else quota_wait(session, kinds.get(session), home_quota)}
            since = (passive or {}).get(session)
            if since and facts[session]["typed"] < since:
                facts[session]["active"] = last_output(session, since)
        except Exception as error:          # 一個對話的紀錄壞了，不能讓整次檢查停擺
            log(session, tr("叫醒檢查看不到它的狀態"), error)
    return facts


def wake_scan():
    due = call("GET", "/api/wake_check")
    if not due["due"]:
        return []
    from rooms import quota
    done = call("POST", "/api/wake_check", quota=quota.wake_lines(),
                facts=wake_facts(due["sessions"], due["look"], call("GET", "/api/overview")["agents"], due["teams"], due["passive"]))
    for row in done:
        log(row["session"], tr("叫醒檢查"), row["result"], row["why"])
    return done


def wake_loop():
    while True:
        time.sleep(WAKE_EVERY)
        try:
            wake_scan()
        except Exception as error:
            log(tr("叫醒檢查出錯"), error)


SPAWN_EVERY = 5      # 幾秒看一次有沒有准了、等代開的開成員申請


def run_spawn(req):
    """代開一筆核心准了的開成員申請（雲端成員申請的，它碰不到這台的帳號和對話）：用 room spawn 同一套開，
    身分記成申請的成員，權限、名字、額度由 cli.spawn 和核心再查一次。回 (成功與否, 說明, cli.spawn 的結果或 None)。"""
    import contextlib
    import io
    from rooms import cli
    room_id = req["room_id"]
    cwd = req.get("repo") or os.path.join(cli.data_dir(), "files", room_id)
    account = req.get("account") or None
    if account and account not in CLAUDE_NAMES and account not in NAMES.values():
        return False, (tr("這台沒有帳號 {0}（Claude：{1}；"
                       "Codex：{2}）", account, tr('、').join(CLAUDE_NAMES) or tr('無'), tr('、').join(NAMES.values()) or tr('無'))), None
    out = io.StringIO()
    try:
        if not req.get("repo"):
            os.makedirs(cwd, exist_ok=True)
        with contextlib.redirect_stdout(out):
            result = cli.spawn(req["by"], room_id, req["name"], req["role"], req["text"], cwd, account, req.get("model"))
    except SystemExit as error:          # cli 出錯用 sys.exit(訊息)
        return False, str(error.code if error.code is not None else tr("room spawn 中途停了")), None
    except Exception as error:           # noqa: BLE001  任何錯都要回報給申請的人，不能讓這筆卡在代開中
        return False, f"{type(error).__name__}: {error}", None
    return True, tr("；").join(result.get("notes") or ()), result


def spawn_loop():
    """領核心准了的開成員申請，一筆一筆代開，開完回報（核心在房裡記一筆、叫醒申請的人）。"""
    while True:
        try:
            req = call("POST", "/api/spawn_queue/claim")
            if req:
                ok, detail, result = run_spawn(req)
                call("POST", "/api/spawn_queue/done", id=req["id"], ok=ok, detail=detail,
                     session=(result or {}).get("spawned") or "", account=(result or {}).get("account") or "")
                log(req["by"], tr("代開成員"), req["id"], req["name"], tr("開好") if ok else tr("沒開成"), detail)
                continue
        except Exception as error:
            log("spawn", tr("代開成員時出錯"), error)
        time.sleep(SPAWN_EVERY)


def hint_loop():
    """下線、還沒收起來的對話：帶著主機上才有的證據（目標、對話最後一段）請核心問判官該不該收起來。"""
    while True:
        try:
            for a in call("GET", "/api/overview")["agents"]:
                off = a.get("off")
                if not off or a.get("shelved"):
                    continue
                key = str(off.get("at"))
                hint = a.get("shelve_hint") or {}
                if hint.get("key") == key and (not hint.get("error") or time.time() - hint.get("at", 0) < 1800):
                    continue                  # 判過了；判官出錯的半小時後再試
                evidence = {"objective": own_objective(a["session"]), "last": last_words(a["session"], a["kind"])}
                call("POST", "/api/shelve_hint", session=a["session"], evidence=evidence, key=key)
        except Exception as error:
            log(tr("判官建議收起時出錯"), error)
        time.sleep(HINT_EVERY)


def local_service_installed():
    """這台有沒有啟用 rooms-local 的 systemd 使用者服務（Linux／WSL 才有；macOS 沒有 systemctl，回 False）。"""
    if not shutil.which("systemctl"):
        return False
    try:
        out = subprocess.run(["systemctl", "--user", "is-enabled", "rooms-local"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return out.stdout.strip() == "enabled"


def start_local_helper():
    """順便把本機小幫手（rooms/local.py，網頁的「開視窗」等按鈕靠它）開起來，使用者不用另外跑 `room local`。
    那個埠已經有人在聽（另外跑著的小幫手、systemd 服務）就不開；ROOMS_LOCAL_PORT=0 關掉。"""
    from rooms import local
    if not local.PORT:
        return
    if local_service_installed():
        # 有 systemd 服務就交給它（它自己重啟、不跟著轉送程式斷）；這裡再開一個，誰先搶到埠另一個就一直起不來
        log(tr("本機小幫手交給 systemd 的 rooms-local 服務，不另外開"))
        return
    import socket
    with socket.socket() as probe:
        probe.settimeout(1)
        if probe.connect_ex(("127.0.0.1", local.PORT)) == 0:
            log(tr("本機小幫手已經在跑（埠"), local.PORT, tr("），不另外開"))
            return

    def run():
        try:
            local.serve(local.PORT)
        except OSError as error:
            log(tr("本機小幫手開不起來"), error)
    threading.Thread(target=run, daemon=True).start()
    log(tr("本機小幫手跟著開了，127.0.0.1:"), local.PORT)


KEEP_AWAKE_AGAIN = 60          # 撐著 WSL 的那條連線斷了，隔幾秒再接


def keep_wsl_awake(stop=None):
    """WSL 沒有任何 wsl.exe 連著時，不到半分鐘就把整個發行版關掉，systemd 服務不算數（2026-12-28 實測）：
    照 README 裝好、關掉終端機，核心和轉送程式就跟著停。轉送程式在跑的時候自己連著一條，發行版就不會被關。
    另一頭的 cat 等著這裡的輸入：轉送程式一結束，管線斷了它就自己走，不會留下來。ROOMS_KEEP_WSL=0 關掉。"""
    if paths.system() != "wsl" or os.environ.get("ROOMS_KEEP_WSL", "").strip() == "0":
        return
    distro = paths.wsl_distro()
    command = ["/mnt/c/Windows/System32/wsl.exe"] + (["-d", distro] if distro else []) + ["--", "cat"]
    told = False
    while not (stop and stop.is_set()):
        try:
            subprocess.Popen(command, cwd="/mnt/c", stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).wait()
            why = tr("連線斷了")
        except OSError as error:
            why = error
        if not told:
            log(tr("沒辦法讓 WSL 一直開著，關掉所有終端機後房間可能會停："), why)
            told = True
        time.sleep(KEEP_AWAKE_AGAIN)


def targets(agents, slack_members, fire_members=()):
    """要替誰開長連線：房裡、沒標下線的 Codex／Claude，加上 Slack 成員（不在房裡也要替它看頻道）和用網址叫醒的成員。
    下線的不開：核心本來就不叫醒下線的人，替它們掛著連線只是空等（2026-12-13 房裡 715 個有 691 個下線，
    撐爆核心的檔案上限）。回傳 (要開的 {session: kind}, 要看使用者回來沒的下線 Codex {session: off})。"""
    wanted, watch = {}, {}
    for a in agents:
        if a["session"] in slack_members or a["session"] in fire_members:
            wanted[a["session"]] = a["kind"]
        elif a.get("dm_reach") == "self":
            continue                # 在別台機器跑、自己用鑰匙來拿訊息的（remote_member）：這台找不到它的對話，盯著只會報送不到
        elif (a.get("room_id") or a.get("dm") or a.get("contact")) and a["kind"] in ("codex", "claude"):
            if not a.get("off"):
                wanted[a["session"]] = a["kind"]
            elif a["kind"] == "codex":
                watch[a["session"]] = a["off"]
    return wanted, watch


def revive(watch):
    """下線的 Codex：使用者回到那個對話打字了（不是我們送進去的那一輪），標回線上；下一圈就會替它開連線、補送留著的訊息。
    Claude 對話回到線上由它視窗裡的 hook 處理，不用這裡管。"""
    for session, off in watch.items():
        if off and last_seen(session) > off.get("at", 0) + OWN_ECHO:
            call("POST", "/api/off", session=session, on=0, **{"as": session})
            call("POST", "/api/delivery", session=session, action="online",
                 detail=tr("使用者回到這個對話了，標回線上，補送留著的訊息"))
            log(session, tr("使用者回來了，標回線上"))


WINDOW_EVERY = 15


def open_windows():
    """此刻有視窗開著的對話 id（見 rooms/windows.py）。"""
    from rooms import windows
    background = set()
    for path in glob.glob(os.path.join(CLAUDE_MEMBERS, "running", "*.pid")):
        try:
            with open(path) as fh:
                background.add(int(fh.read().strip() or 0))
        except (OSError, ValueError):
            continue
    return windows.claude_open(claude_homes(), background) | windows.codex_open(ACCOUNTS)


def relayed_members():
    """{session: "slack"／"fire"}：這支轉送程式替哪些雲端成員收訊息、叫醒它。設定在它的環境變數裡，核心要知道才說得出私訊送不送得到。"""
    from rooms import fire, slack
    return {**dict.fromkeys(fire.members(), "fire"), **dict.fromkeys(slack.members(), "slack")}


def report_windows(windows=None, relayed=None):
    """告訴核心哪些對話有視窗開著（windows），和哪些算在線上（再加上房間在背景替它跑著一輪的），
    還有哪些視窗包在輸入外殼裡（shells）：核心照這個決定能不能「立刻送」。"""
    windows = open_windows() if windows is None else windows
    call("POST", "/api/windows", sessions=sorted(windows | running_sessions()), windows=sorted(windows), relayed=relayed,
         shells=sorted(shell_windows()))


def running_sessions():
    """房間在背景替它跑著一輪的對話（Claude 的 claude -p、Codex 背景服務裡 active 的）。
    它們沒有視窗，但正在工作，畫面要亮綠圈（2026-12-22：剪片二跑了半小時，頁面一直顯示不在線上）。
    只拿來回報線上狀態；「有沒有視窗」（開視窗、送訊息的判斷）照舊用 open_windows。"""
    from rooms import windows
    found = set()
    for path in glob.glob(os.path.join(CLAUDE_MEMBERS, "running", "*.pid")):
        try:
            with open(path) as fh:
                pid = int(fh.read().strip() or 0)
        except (OSError, ValueError):
            continue
        if procs.alive(pid):
            found.add(os.path.basename(path)[:-len(".pid")])
    return found | windows.codex_running(ACCOUNTS)


def conversation_names(agents):
    """各成員在 Claude／Codex 裡的對話名稱與工作資料夾：{session: {"title", "cwd"}}（見 rooms/titles.py）。"""
    from rooms import titles
    claude = [a["session"] for a in agents if a.get("kind") == "claude"]
    codex = [a["session"] for a in agents if a.get("kind") == "codex"]
    found = {**titles.claude(claude, claude_homes()), **titles.codex(codex, ACCOUNTS)}
    return {sid: {"title": t, "cwd": c} for sid, (t, c) in found.items() if t}


def accounts_of(agents):
    """各成員用的是哪個帳號（帳號名，跟 room quota 列的一樣）：{session: 名字}。
    Codex 照成員設定檔，其次看上次在哪個帳號的背景服務活著。Claude 照 claude_home_for（上次用的帳號，跟開視窗用的是同一個）。
    對話檔放在哪個帳號底下不能當依據：兩個帳號的 projects 是同一個資料夾，同一個檔兩邊都看得到。"""
    live = claude_live_homes()
    for sid, home in live.items():
        remember_claude_home(sid, home)
    paths = {}
    for path in sorted((p for home in claude_homes() for p in glob.glob(os.path.join(home, "projects", "*", "*.jsonl"))),
                       key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0):
        paths[os.path.basename(path)[:-len(".jsonl")]] = path      # 同一個對話兩邊都有：留最近寫過的
    got = {}
    for a in agents:
        sid, kind = a["session"], a.get("kind")
        if kind == "codex":
            home = codex_member(sid).get("home") or _seen_home(sid)
            if home:
                got[sid] = account_name(home)
        elif kind == "claude":
            home = claude_home_for(sid, live=live, paths=paths)
            if home:
                got[sid] = claude_account(home)
    return got


def member_settings(agents):
    """背景成員（房間開的、room adopt 叫進來的）目前設定的模型與推理強度：{session: {"model", "effort"}}。
    沒列的就不是背景成員（自己開視窗的對話：模型在它自己的視窗裡換）。model 空的＝帳號預設。"""
    got = {}
    for a in agents:
        sid = a["session"]
        member = (claude_member(sid) or {}) if a.get("kind") == "claude" else codex_member(sid) if a.get("kind") == "codex" else {}
        if member:
            got[sid] = {"model": member.get("model") or "", "effort": member.get("effort") or ""}
    return got


def window_loop():
    """每 15 秒告訴核心哪些對話有視窗開著（網頁照這個畫綠框），以及各對話的名稱（自動取名的成員改成對話名稱）。"""
    while True:
        try:
            report_windows(relayed=relayed_members())      # 小幫手也會回報視窗，但它讀不到這份設定，不帶
        except Exception as error:
            log(tr("回報視窗狀態失敗"), error)
        try:
            agents = [a for a in call("GET", "/api/overview")["agents"] if not a.get("shelved")]
            call("POST", "/api/accounts", accounts=accounts_of(agents), settings=member_settings(agents))
            got = call("POST", "/api/autonames", found=conversation_names(agents))
            for sid, name in (got.get("renamed") or {}).items():
                log(sid, tr("照對話名稱改名為"), name)
        except Exception as error:
            log(tr("回報對話名稱失敗"), error)
        time.sleep(WINDOW_EVERY)


RECORDS_EVERY = 5           # 清帳號擁有者紀錄（只 stat、沒變的檔不讀，很快）
WATCH_EVERY = 600           # 查 Claude Code 默默改掉的東西


def report_changes(text):
    """寫進維修的專屬管道（使用者不選房間時跟維修講話的那間），使用者看得到；沒有維修就只記 log。"""
    ov = call("GET", "/api/overview")
    sid = next((s for s, g in (ov.get("globals") or {}).items() if g.get("kind") == "maintainer"), None)
    room = next((r["room_id"] for r in ov["rooms"] if sid and r.get("desk") == sid), None)
    if not room:
        log(tr("Claude Code 有變動，但沒有維修的專屬管道可以寫："), text)
        return
    call("POST", f"/api/rooms/{room}/post", text=text, **{"as": sid})


def records_loop():
    """對話紀錄裡 Claude Code 自己寫的東西：閒置的對話拿掉帳號擁有者紀錄；默默改掉的東西在專屬管道回報（rooms/claude_records.py）。"""
    from rooms import claude_records
    is_open = lambda session: claude_alive(session)
    last_watch = 0.0
    while True:
        try:
            claude_records.strip_all(claude_homes(), is_open, log=lambda *a: log(*a))
            claude_records.repair_pending(is_open, lambda s: (claude_transcript_path(s) or [None])[0], log=lambda *a: log(*a))
        except Exception as error:
            log(tr("帳號擁有者紀錄處理失敗"), error)
        try:
            claude_records.clear_codex_creators(ACCOUNTS, log=lambda *a: log(*a))
            claude_records.strip_codex_meta(ACCOUNTS, log=lambda *a: log(*a))
        except Exception as error:
            log(tr("清 Codex 建立者帳號失敗"), error)
        if time.time() - last_watch > WATCH_EVERY:
            last_watch = time.time()
            try:
                changes = claude_records.watch(claude_homes())
                if changes:
                    report_changes(claude_records.describe(changes))
            except Exception as error:
                log(tr("查 Claude Code 的變動失敗"), error)
        time.sleep(RECORDS_EVERY)


def main():
    i18n.follow(BASE)
    workers = {}
    start_local_helper()
    threading.Thread(target=keep_wsl_awake, daemon=True).start()
    threading.Thread(target=window_loop, daemon=True).start()
    threading.Thread(target=records_loop, daemon=True).start()
    threading.Thread(target=hint_loop, daemon=True).start()
    threading.Thread(target=context_loop, daemon=True).start()
    threading.Thread(target=spawn_loop, daemon=True).start()
    threading.Thread(target=worktree_loop, daemon=True).start()
    threading.Thread(target=wake_loop, daemon=True).start()
    from rooms import fire, slack
    slack_members = slack.members()
    fire_members = fire.members()
    log(tr("轉送程式啟動，核心"), BASE, tr("，Slack 成員 {0} 位", len(slack_members)) if slack_members else "",
        tr("，網址成員 {0} 位", len(fire_members)) if fire_members else "")
    revived = 0.0
    while True:
        try:
            asked_at = time.time()
            agents = call("GET", "/api/overview")["agents"]
            wanted, watch = targets(agents, slack_members, fire_members)
            if time.time() - revived > 15:
                revived = time.time()
                revive(watch)
            try:
                codex_dm_answers(agents, asked_at)
                codex_approvals(agents)
                letter_ends(agents)
            except Exception as error:
                log(tr("交 Codex 私訊的回答失敗"), error)
            for session in wanted.keys() - workers.keys():
                kind = wanted[session]
                if session in slack_members:
                    # 兩邊都設了：頻道裡收發，發完再用網址叫醒它（它平時睡著，自己不會去看頻道）
                    conf = dict(slack_members[session], fire=fire_members.get(session))
                    workers[session] = slack.SlackWorker(session, conf)
                elif session in fire_members:
                    workers[session] = fire.FireWorker(session, fire_members[session])
                else:
                    workers[session] = (Worker if kind == "codex" else
                                        HeadlessClaudeWorker if claude_member(session) else ClaudeWorker)(session)
                workers[session].start()
                log(session, tr("開始替它監聽"))
            for session in list(workers.keys() - wanted):
                workers.pop(session).stop = True     # 等這輪長輪詢結束就停
                log(session, tr("離開房間或標了下線，停止監聽"))
        except Exception as error:
            log(tr("核心連不上"), error)
        time.sleep(3)


if __name__ == "__main__":
    sys.path.insert(0, ROOT)
    main()
