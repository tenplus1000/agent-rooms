"""本機小幫手：讓房間畫面看得到、按得到本機其他工具的東西（只在使用者自己的電腦上，綁 127.0.0.1）。

目前接兩樣，都是選配，裝了才出現：
- acc（Agent Context Controller）：點成員的點多一個「acc」鈕，看那個對話的目前目標、擱置、已結案、工作紀錄，
  以及它專案上等使用者決定的 Super 建議。找法：PATH 上的 `acc`（或 ROOMS_ACC_REPO 指到 repo）。
- 判斷層的建議佇列：ROOMS_JUDGMENT_LAYER 指到那個資料夾才接，照它的命令列介面 list／decide。
- 本機工具（畫面右側的小球）：看有沒有在跑、照登記的指令啟動、產生 repo 的程式圖。
- 成員這一輪在做什麼：讀它的對話紀錄整理成一步一行（rooms/doing.py），給私訊對話框點開看，只讀。
- 手機傳來的一段文字放進這台電腦的剪貼簿（rooms/clipboard.py），不留紀錄。
- 剪貼簿同步：電腦上新複製的文字交給核心，送到手機的剪貼簿（rooms/clipwatch.py），可以關。
- 本機頁開「朋友」要的使用者鑰匙（rooms/owner_key.py）：從鑰匙檔讀，沒有就發一把，使用者不用自己貼。
- 開一個新對話：在這台電腦開新的終端機視窗跑全新的 Claude 或 Codex，開好就登記，出現在「沒進房」。
- 開視窗：Claude 或 Codex 成員按一下，開新的終端機視窗接回那個對話（在它原本的資料夾、用原本的帳號；Codex 接上同一個背景服務）。

核心跑在容器裡碰不到這些，所以由這支在主機上跑、頁面直接連。任何網頁都能連 127.0.0.1，
所以每個請求都要帶 X-Rooms-Local 標頭（逼瀏覽器先問過 CORS），而且只認 ROOMS_LOCAL_ORIGINS 列的來源。

  room local            # 預設 127.0.0.1:8777（ROOMS_LOCAL_PORT）
"""

import functools
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from rooms import i18n
from rooms.i18n import tr

PORT = int(os.environ.get("ROOMS_LOCAL_PORT", "8777"))
_core_port = urlparse(os.environ.get("ROOMS_URL", "")).port or 8775       # 核心換了埠，頁面就從那個埠開
ORIGINS = {o.strip().rstrip("/") for o in os.environ.get(
    "ROOMS_LOCAL_ORIGINS", f"http://localhost:{_core_port},http://127.0.0.1:{_core_port}").split(",") if o.strip()}


@functools.lru_cache(maxsize=1)
def acc():
    """回 (GoalsModule, RapportModule, acc.web.server, root)；沒裝 acc 回 None。"""
    repo = os.environ.get("ROOMS_ACC_REPO", "").strip()
    if not repo:
        exe = shutil.which("acc")
        if not exe:
            return None
        repo = str(Path(os.path.realpath(exe)).parent.parent)       # <repo>/bin/acc
    try:
        if repo not in sys.path:
            sys.path.insert(0, repo)
        from acc import core
        from acc.modules.goals import GoalsModule
        from acc.modules.rapport import RapportModule
        from acc.web import server
        return GoalsModule, RapportModule, server, core.get_root
    except Exception:
        return None


def jl_dir():
    path = os.environ.get("ROOMS_JUDGMENT_LAYER", "").strip()
    return path if path and (Path(path) / "jl" / "suggestions.py").exists() else None


def jl(*args):
    env = dict(os.environ)
    if acc():
        # 接受建議時佇列自己叫 acc（找 PATH 上的 acc）；systemd 的 PATH 常常沒有它，把找到的那個補上
        bin_dir = str(Path(sys.modules["acc"].__file__).resolve().parent.parent / "bin")
        env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")
    out = subprocess.run([sys.executable, "-m", "jl.suggestions", *args], cwd=jl_dir(), env=env,
                         capture_output=True, text=True, timeout=30)
    if out.returncode:
        raise RuntimeError((out.stderr or out.stdout).strip()[-400:] or tr("判斷層回錯"))
    return json.loads(out.stdout)


def caps():
    return {"acc": acc() is not None, "jl": jl_dir() is not None, "open": True, "folder": True, "window_batch": True, "new": True,
            "window_accounts": window_accounts()}


def window_accounts():
    """「開視窗」旁邊的帳號選單：{"claude": [名字…], "codex": [名字…]}。Claude、Codex 分開算，
    某一種可選的不到兩個就是空清單，頁面上那種對話就不出現小箭頭。"""
    from rooms import dispatch
    try:
        dispatch.refresh_accounts()
        return {kind: [r["name"] for r in dispatch.window_accounts(kind)] for kind in ("claude", "codex")}
    except Exception:
        return {"claude": [], "codex": []}


def windows_explorer():
    """WSL 裡的 explorer.exe 完整路徑：小幫手用系統服務啟動時，PATH 裡沒有 Windows 的資料夾，
    只寫 explorer.exe 會找不到（2026-12-15 重啟小幫手後「資料夾」按鈕報錯）。"""
    found = shutil.which("explorer.exe")
    if found:
        return found
    try:
        unix = subprocess.run(["wslpath", "-u", r"C:\Windows\explorer.exe"], capture_output=True,
                              text=True, timeout=5).stdout.strip()
        if unix and os.path.exists(unix):
            return unix
    except (OSError, subprocess.SubprocessError):
        pass
    return "/mnt/c/Windows/explorer.exe"


def folder_command(path):
    """用這台電腦的檔案管理員打開資料夾的指令：macOS 用 Finder、WSL 用 Windows 檔案總管、Windows 用 explorer、其他 Linux 用 xdg-open。"""
    from rooms import paths
    system = paths.system()
    if system == "darwin":
        return ["open", str(path)]
    if system == "windows":
        return ["explorer", str(path)]
    if system == "wsl":
        # 不傳 \\wsl.localhost\… 參數：Windows 10 的檔案總管收到 WSL 傳來的 UNC 路徑會退回開「文件」、也不報錯
        # （朋友 Win10 19045＋Ubuntu-24.04 回報，Win11 沒事）。改成在那個資料夾裡執行 explorer.exe .，兩邊都開對；cwd 由 open_folder 給。
        return [windows_explorer(), "."]
    return ["xdg-open", str(path)]


def open_folder(room_id):
    """房間資料夾（核心存附件與成員放的檔的地方：<data>/files/<房號>）用檔案管理員打開；還沒有就先建。"""
    import re
    from rooms import cli
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", room_id or ""):
        raise ValueError(tr("房號不對"))
    path = Path(cli.data_dir()) / "files" / room_id
    path.mkdir(parents=True, exist_ok=True)
    cmd = folder_command(path)
    if not shutil.which(cmd[0]):
        return {"opened": False, "why": tr("這台電腦沒有 {0}，資料夾在 {1}", cmd[0], path), "path": str(path)}
    failed = launch_failed(cmd, cwd=str(path))
    if failed:
        return {"opened": False, "why": tr("打不開檔案總管（{0}）。資料夾在 {1}", failed, path), "path": str(path)}
    return {"opened": True, "path": str(path)}


WSL_INTEROP_HINT = "WSL 跑不了 Windows 程式：WSL 的 Windows 互通沒作用（常見原因是開了 systemd 把它清掉，或 /etc/wsl.conf 關了 interop）"


def launch_failed(cmd, wait=3, cwd=None):
    """開檔案管理員，等幾秒看有沒有失敗；失敗回一句原因，成功或還在跑回空字串。
    原本送出就回「打開了」：WSL 的 Windows 互通壞掉時 explorer.exe 一啟動就失敗，畫面卻說打開了。
    explorer.exe 成功時也會回 1，所以只看「沒能執行」和錯誤輸出，不看回傳碼。"""
    from rooms import paths
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True, cwd=cwd)
    except OSError as error:
        if paths.system() == "wsl" and cmd[0].lower().endswith(".exe"):
            return tr(WSL_INTEROP_HINT)
        return str(error)
    try:
        _, err = proc.communicate(timeout=wait)
    except subprocess.TimeoutExpired:
        return ""                       # 還在跑：檔案管理員開著（xdg-open 有時會等視窗關掉）
    err = (err or b"").decode("utf-8", "replace").strip()
    if paths.system() == "wsl" and cmd[0].lower().endswith(".exe"):
        return tr(WSL_INTEROP_HINT) if err else ""
    return (err.splitlines() or [tr("結束碼 {0}", proc.returncode)])[-1][:200] if proc.returncode else ""


def open_window(session, account=""):
    """開新視窗接回這個 Claude 對話，跟轉送程式叫醒關掉的視窗走同一條路，只是不送任何話。
    account：使用者在「開視窗」旁的選單挑的帳號名字（只認 dispatch.window_accounts 列的）；沒給就用原本的帳號。"""
    from rooms import dispatch
    if not session:
        raise ValueError(tr("沒有指定對話"))
    found = dispatch.claude_transcript(session)
    if not found:
        codex = dispatch.codex_target(session)
        if not codex:
            return {"opened": False, "why": tr("這台電腦上找不到這個對話的紀錄（可能是 Windows 桌面版或別台電腦的）")}
        home = codex[0]
        if account:
            home = dispatch.account_home("codex", account)
            if not home:
                raise ValueError(tr("沒有這個 Codex 帳號：{0}", account))
        from rooms import windows
        if dispatch.window_open(session) or session in windows.codex_open(dispatch.ACCOUNTS):
            return {"opened": False, "why": tr("這個對話已經有視窗開著了")}
        if any(session in windows.codex_running([h]) for h in dispatch.ACCOUNTS if os.path.realpath(h) != os.path.realpath(home)):
            # 同一個帳號的視窗會接上正在跑的那一輪；換帳號就是兩個背景服務各寫各的
            return {"opened": False, "why": tr("它正在用另一個帳號在背景跑一輪，做完再換帳號開")}
        why = dispatch.open_codex(session, session[:8], home, codex[1])
        return {"opened": not why, "why": why, "cwd": codex[1]}
    home = found[3]
    if account:
        home = dispatch.account_home("claude", account)
        if not home:
            raise ValueError(tr("沒有這個 Claude 帳號：{0}", account))
    with dispatch.claude_gate(session):         # 看完到開之間，轉送程式不能剛好在背景開一輪
        if dispatch.claude_running(session):
            return {"opened": False, "background": True, "why": tr("正在背景跑一輪，做完才能開視窗（按「做完自動開」）")}
        if dispatch.window_alive(session):
            return {"opened": False, "why": tr("這個對話已經有視窗開著了")}
        # 權限模式照實際開的那個帳號的設定：選了另一個帳號時，found[2] 是原帳號設定的，不能沿用
        mode = (dispatch.configured_mode(home) or found[4]) if home != found[3] else found[2]
        why = dispatch.open_claude(session, session[:8], found[1], mode, home, prompt=None)
    return {"opened": not why, "why": why, "cwd": found[1]}


def installed(kind, home):
    """這台有沒有裝這個程式。小幫手的 PATH 常常比較短，找不到再問登入的 shell（視窗腳本就是用它跑）。"""
    from rooms import dispatch, paths
    exe = dispatch.CLAUDE_BIN if kind == "claude" else paths.codex_bin(home)
    if shutil.which(exe):
        return True
    try:
        return subprocess.run(["bash", "-lc", 'command -v -- "$0"', exe], stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


_new_lock = threading.Lock()
_new_taken = set()           # 已經認領的 Codex 對話：同時開兩個時，兩邊不會認到同一個


def new_conversation(kind, account="", cwd=""):
    """使用者按「開一個新對話」：開新的終端機視窗跑全新的 claude／codex。
    新對話要等使用者打了第一句話，hook 才會登記；這裡在背景等它起來就先登記（_register_new），一開就看得到。
    開不了的原因放在 why（不丟例外）：手機經轉送時，錯誤的本文不會送過去。"""
    import uuid
    from rooms import dispatch, windows
    if kind not in ("claude", "codex"):
        raise ValueError(tr("只能開 claude 或 codex"))
    home = dispatch.account_home(kind, account) if account else dispatch.CLAUDE_HOME if kind == "claude" else dispatch.ACCOUNTS[0]
    if not home:
        return {"opened": False, "why": tr("這台沒有這個帳號：{0}", account)}
    folder = os.path.expanduser(str(cwd or "").strip() or "~")
    if not os.path.isabs(folder) or not os.path.isdir(folder):
        return {"opened": False, "why": tr("這台電腦上沒有這個資料夾：{0}（要寫完整路徑，或用 ~ 開頭）", folder)}
    if not installed(kind, home):
        return {"opened": False, "why": tr("這台電腦找不到 {0}，要先安裝", "Claude Code" if kind == "claude" else "Codex")}
    key = str(uuid.uuid4())
    loaded, running = set(), set()
    if kind == "codex":
        dispatch._sock(home)                # 背景服務沒開就先開：視窗接在它上面，房間之後才送得進去
        loaded, running = set(windows._loaded(home)), {pid for pid, _, _ in windows._codex_windows()}
    why = dispatch.new_window(kind, key, home, folder)
    if not why:
        find = (lambda: _claude_started(key, home)) if kind == "claude" else _codex_finder(home, folder, loaded, running)
        threading.Thread(target=_register_new, args=(kind, home, folder, find), daemon=True).start()
    return {"opened": not why, "why": why}


def _claude_started(session, home):
    """回 (對話 id 或 None, 視窗還在不在)。id 是開之前就指定好的；停在登入、信任資料夾時程式在、對話還沒開始。"""
    from rooms import procs, windows
    if session in windows.claude_open([home]):
        return session, True
    return None, any("--session-id" in args and session in args for _, args in procs.all_args())


def _codex_finder(home, folder, loaded, running):
    """回一個函式，每次叫都找一次這個新視窗的對話 id。loaded、running：開之前就有的對話和視窗程式。
    - 接在背景服務上的：還沒打字就載入了，找服務裡新多出來、在這個資料夾的。
    - 沒接上服務、自己跑的：第一句話之後才有紀錄檔，看新的 codex 程式開著哪一個。"""
    from rooms import windows

    def find():
        pids = {pid for pid, _, args in windows._codex_windows() if pid not in running and "resume" not in args}
        got = [tid for tid, where in windows.codex_loaded_in(home).items()
               if tid not in loaded and where and os.path.realpath(where) == os.path.realpath(folder)]
        got += [m.group(1) for _, path in windows._open_files(pids) if (m := windows.ROLLOUT.search(path))]
        with _new_lock:
            tid = next((t for t in got if t not in _new_taken), None)
            if tid:
                _new_taken.add(tid)
        return tid, bool(pids)
    return find


def _register_new(kind, home, folder, find, limit=3600, start=90, poll=2, slow=10):
    """等新視窗的對話起來，登記成一個沒進房的點，並馬上回報視窗（畫面上就是在線上）。
    第一次用可能停在登入或信任資料夾：視窗還在就繼續等，關掉了就停；start 秒內沒看到視窗也停。"""
    from rooms import cli, dispatch
    began, seen, session = time.time(), False, None
    while time.time() - began < limit:
        try:
            if not session:
                session, up = find()
                if not session and not up and (seen or time.time() - began > start):
                    return None
                seen = seen or up
            if session:
                name = cli.folder_name(folder)
                dispatch.call("POST", "/api/register", session=session, kind=kind, name=name, auto_name="1")
                (dispatch.remember_claude_home if kind == "claude" else dispatch._seen_home)(session, home)
                dispatch.report_windows()
                return session
        except Exception as error:           # 核心剛好在重啟之類：下一輪再試
            print(tr("登記新對話失敗"), session or kind, error, flush=True)
        time.sleep(poll if time.time() - began < start else slow)
    return None


CHAT_JUST_OPENED = 10        # 這幾秒內剛開過（這裡或轉送程式開的）就等它起來，不再開一個


def open_chat(session):
    """使用者按「對話」：它的視窗沒開著就用上次的帳號開（跟「開視窗」不選帳號同一條路）；背景正在跑一輪就排在做完之後。
    回 state：open 已經開著、opening 正在開、queued 等背景那一輪、failed 開不了（why 是原因）。
    視窗真的開好由 _report_when_open 馬上回報核心（不等轉送程式 15 秒一次的回報），頁面看核心的狀態解鎖輸入框。"""
    from rooms import dispatch
    if not session:
        raise ValueError(tr("沒有指定對話"))
    if session in dispatch.open_windows():
        dispatch.report_windows()
        return {"state": "open"}
    if time.time() - dispatch.reopened(session)[1] < CHAT_JUST_OPENED:
        got = {"state": "opening"}
    else:
        r = open_after(session)
        if not (r.get("queued") or r.get("opened")):
            return {"state": "failed", "why": r.get("why") or tr("開不了視窗")}
        if r.get("opened"):
            dispatch.reopened(session, 0)          # 轉送程式看得到剛開過：它這時收到找這個人的訊息就不會再開一個
        got = {"state": "queued" if r.get("queued") else "opening"}
    threading.Thread(target=_report_when_open, args=(session,), daemon=True).start()
    return got


def _report_when_open(session, limit=90, poll=1):
    from rooms import dispatch
    deadline = time.time() + limit
    while time.time() < deadline:
        try:
            if os.path.exists(dispatch.open_after_path(session)):
                deadline = time.time() + limit     # 還在等背景那一輪做完：從開始開視窗才算時間
            windows = dispatch.open_windows()
            if session in windows:
                dispatch.report_windows(windows)
                return
        except Exception as error:
            print(tr("回報視窗開好了失敗"), session, error, flush=True)
        time.sleep(poll)


def window_state(session):
    """給「開視窗」那顆鈕看：成員是不是正在背景跑一輪、是不是已經按了做完自動開。"""
    from rooms import dispatch
    return {"background": dispatch.claude_running(session),
            "pending": os.path.exists(dispatch.open_after_path(session))}


def window_states(sessions):
    """只回傳名單裡有背景工作或排隊的成員。不逐人開檔，也不接受外來的檔案路徑。"""
    from rooms import dispatch

    def names(folder):
        try:
            return os.listdir(os.path.join(dispatch.CLAUDE_MEMBERS, folder))
        except FileNotFoundError:
            return []

    if not isinstance(sessions, list) or not all(isinstance(s, str) for s in sessions):
        raise ValueError(tr("sessions 必須是字串清單"))
    active = {name[:-4] for name in names("running") if name.endswith(".pid")}
    active.update(names("open-after"))
    return {sid: state for sid in active.intersection(sessions)
            if any((state := window_state(sid)).values())}


_after_lock = threading.Lock()
_after_thread = None


def open_after(session):
    """背景這一輪跑完就開視窗。沒在跑就直接開。"""
    from rooms import dispatch
    global _after_thread
    if not dispatch.claude_running(session):
        return open_window(session)
    path = dispatch.open_after_path(session)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w").close()
    with _after_lock:
        if not (_after_thread and _after_thread.is_alive()):
            _after_thread = threading.Thread(target=_watch_open_after, daemon=True)
            _after_thread.start()
    return {"queued": True}


def _watch_open_after(poll=3):
    """等著開視窗的成員：背景那一輪一結束就開。小幫手重啟後也會接著等（記號放在檔案裡）。"""
    from rooms import dispatch
    folder = os.path.dirname(dispatch.open_after_path("x"))
    while True:
        try:
            waiting = os.listdir(folder) if os.path.isdir(folder) else []
        except OSError:
            waiting = []
        if not waiting:
            return
        for session in waiting:
            if dispatch.claude_running(session):
                continue
            try:
                got = open_window(session)
                print(tr("做完自動開"), session, got, flush=True)
            except Exception as error:
                print(tr("做完自動開失敗"), session, error, flush=True)
            try:
                os.remove(os.path.join(folder, session))
            except OSError:
                pass
        time.sleep(poll)


def _goals():
    Goals, Rapport, server, root = acc()
    r = root()
    return Goals(r), Rapport(r), server


def session_view(sid):
    """這個對話的 acc 狀態＋跟它有關、等使用者決定的建議。"""
    out = {"acc": None, "log": "", "super": [], "suggestions": []}
    if acc():
        goals, rapport, server = _goals()
        s = goals.load_session(sid)
        if s:
            out["acc"] = server._session_view(goals, rapport, s)
            try:
                out["log"] = goals.work_log(sid)
            except Exception as exc:
                out["log"] = tr("（讀不到工作紀錄：{0}）", exc)
            project = s.get("project") or ""
            if project:
                out["super"] = [dict(x, project=project) for x in goals.suggestions_view(project)
                                if x.get("status") == "pending"]
    if jl_dir():
        out["suggestions"] = jl("list", "--session", sid)
    return out


def badges(sids):
    """{session: 等決定的建議數}：只算這個對話自己的（判斷層的建議）。Super 建議掛在專案上，
    同專案的每個點都掛同一個數字反而看不出誰有事，所以只在 acc 面板裡列。"""
    counts = {sid: 0 for sid in sids}
    if jl_dir():
        for x in jl("list"):
            sid = (x.get("subject") or {}).get("session")
            if sid in counts:
                counts[sid] += 1
    return counts


def loose(sids):
    """等使用者決定、卻掛不到畫面上任何一個點的建議：沒有 session 的（例如記憶條目過期），
    或 session 不在畫面上的（不在任何房間、已收起的對話）。畫面上用一張卡列出來。"""
    if not jl_dir():
        return []
    shown = set(sids)
    return [x for x in jl("list") if (x.get("subject") or {}).get("session") not in shown]


def decide(data):
    """接受／拒絕一則建議：Super 建議交給 acc，判斷層的交給佇列（它自己執行並記下結果）。"""
    choice = data.get("choice")
    if choice not in ("accept", "reject"):
        raise ValueError(tr("choice 要是 accept 或 reject"))
    if data.get("source") == "super":
        if not acc():
            raise ValueError(tr("這台沒有 acc"))
        goals, _, _ = _goals()
        fn = goals.accept_suggestion if choice == "accept" else goals.reject_suggestion
        return fn(data["project"], data["id"])
    if not jl_dir():
        raise ValueError(tr("這台沒有判斷層"))
    from rooms.identity import USER
    return jl("decide", data["id"], choice, "--by", USER, "--via", "room")


# ── 本機工具：看有沒有在跑、照登記的指令啟動、產生程式圖。工具的資料以核心登記的為準，頁面送來的只拿代號 ──

CORE = os.environ.get("ROOMS_URL", "http://127.0.0.1:8775")


def core_tools():
    from rooms.identity import USER
    with urllib.request.urlopen(f"{CORE}/api/tools?as={USER}", timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))["result"]


class ToolPortMismatch(ValueError):
    """主機轉送限定的工具埠與現在的登記不符。"""


def _port_matches(tool, expected_port):
    url = f"http://127.0.0.1:{expected_port}"
    return tool.get("url") in (url, url + "/")


def _tool(tool_id, expected_port=None):
    tool = next((t for t in core_tools() if t["id"] == tool_id), None)
    if not tool:
        raise ValueError(tr("沒有這個工具：{0}", tool_id))
    # 轉送驗過後，登記還可能被改動。執行時再核對這次取到的同一份資料。
    if expected_port is not None and not _port_matches(tool, expected_port):
        raise ToolPortMismatch(tr("工具埠與主機轉送清單不符"))
    return tool


def _alive(url):
    u = urlparse(url)
    try:
        with socket.create_connection((u.hostname or "127.0.0.1", u.port or (443 if u.scheme == "https" else 80)), timeout=0.4):
            return True
    except OSError:
        return False


def tool_status(ports=None):
    return {t["id"]: _alive(t["url"]) for t in core_tools()
            if ports is None or (t["id"] in ports and _port_matches(t, ports[t["id"]]))}


def _own_scope(tool_id):
    """systemd 底下（Linux／WSL）：工具放進自己的 scope。小幫手是 systemd 使用者服務時，它開的程式預設跟它同一個 cgroup，
    服務一重啟（例如更新程式後）整組會被殺掉，從頁面開的工具就跟著停了；換到自己的 scope 就不受小幫手重啟影響。
    沒有 systemd（macOS、沒開 systemd 的 WSL）就照原本直接開。"""
    if sys.platform != "linux" or not shutil.which("systemd-run") or not os.path.isdir("/run/systemd/system") \
            or not os.environ.get("XDG_RUNTIME_DIR"):
        return []
    unit = f"rooms-tool-{tool_id}-{int(time.time())}"
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={unit}"]


def start_tool(tool_id, expected_port=None):
    """照核心登記的啟動指令，在 repo 資料夾裡背景跑起來（關掉頁面也不會停）；輸出寫進記錄檔。"""
    tool = _tool(tool_id, expected_port)
    if not tool.get("start"):
        raise ValueError(tr("{0} 沒登記怎麼啟動", tool['name']))
    if _alive(tool["url"]):
        return {"id": tool_id, "already": True}
    logs = Path(os.path.expanduser("~/.local/state/agent-rooms/tools"))
    logs.mkdir(parents=True, exist_ok=True)
    out = open(logs / f"{tool_id}.log", "ab")
    subprocess.Popen(_own_scope(tool_id) + ["bash", "-lc", tool["start"]], cwd=os.path.expanduser(tool.get("repo") or "~"),
                     stdout=out, stderr=out, stdin=subprocess.DEVNULL, start_new_session=True)
    return {"id": tool_id, "started": True, "log": str(logs / f"{tool_id}.log")}


def _listeners(url):
    """在聽這個網址那個埠的程式（pid）。用 ss 找，不管是不是房間開的（例如別的對話開的也停得掉）。"""
    port = urlparse(url).port
    if not port:
        return []
    out = subprocess.run(["ss", "-ltnpH", f"sport = :{port}"], capture_output=True, text=True, timeout=5).stdout
    return sorted({int(p) for p in __import__("re").findall(r"pid=(\d+)", out)})


def stop_tool(tool_id, expected_port=None):
    """停掉在聽這個工具埠的程式（先禮貌地請它停，兩秒還在就強制）。轉進來的網址（例如 ssh 轉發）不停。"""
    import signal
    import time
    tool = _tool(tool_id, expected_port)
    if not tool.get("start"):
        raise ValueError(tr("{0} 不是在這台跑的（沒登記啟動指令），不能從這裡停", tool['name']))
    pids = _listeners(tool["url"])
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    for _ in range(20):
        if not _listeners(tool["url"]):
            break
        time.sleep(0.1)
    for pid in _listeners(tool["url"]):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    return {"id": tool_id, "stopped": pids}


def restart_tool(tool_id, expected_port=None):
    stop_tool(tool_id, expected_port)
    import time
    for _ in range(30):
        if not _alive(_tool(tool_id, expected_port)["url"]):
            break
        time.sleep(0.1)
    return start_tool(tool_id, expected_port)


def tool_map(tool_id, expected_port=None):
    from rooms import codemap
    tool = _tool(tool_id, expected_port)
    if not tool.get("repo"):
        raise ValueError(tr("{0} 沒登記 repo", tool['name']))
    path, text = codemap.write(tool_id, os.path.expanduser(tool["repo"]))
    return {"id": tool_id, "path": str(path), "text": text}


# ── 帳號額度：畫面左邊的額度欄（rooms/quota.py 讀；帳號清單是這台機器自己的，可以從畫面加） ──

def member_accounts():
    """{session: 帳號名}：房間開的成員各自開在哪個帳號（記在成員檔裡）。"""
    out = {}
    base = Path(os.path.expanduser("~/.local/state/agent-rooms"))
    for sub in ("codex-members", "claude-members"):
        for f in (base / sub).glob("*.json"):
            try:
                acc = json.loads(f.read_text(encoding="utf-8")).get("account")
            except (OSError, ValueError):
                continue
            if acc:
                out[f.stem] = acc
    return out


def accounts_view(force=False):
    from rooms import quota
    from rooms.identity import USER
    rows = quota.all_usage(force)
    try:
        with urllib.request.urlopen(f"{CORE}/api/overview?as={USER}", timeout=5) as resp:
            agents = json.loads(resp.read().decode("utf-8"))["result"]["agents"]
    except Exception:
        agents = []
    where = member_accounts()
    from rooms import dispatch
    try:
        busy = dispatch.running_sessions()
    except Exception:
        busy = set()
    # 「在跑」＝此刻真的在跑一輪的成員（Claude 背景 claude -p 還活著、Codex 背景服務裡 active），
    # 不是「在房裡、沒標下線」：停了很久沒人標下線的也會被算進去（2026-12-22：標10b32、標10d1 從 12-19 一直列著）
    for row in rows:
        names = [a["name"] for a in agents if where.get(a["session"]) == row["name"] and a["session"] in busy]
        row.update(running=len(names), running_names=names)
    return rows


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _origin(self):
        origin = (self.headers.get("Origin") or "").rstrip("/")
        return origin if origin in ORIGINS else None

    def _send(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        origin = self._origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        origin = self._origin()
        self.send_response(204 if origin else 403)
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Rooms-Local")
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Vary", "Origin")
        self.end_headers()

    def _allowed(self):
        # 沒帶標頭（例如別的網頁偷送的簡單請求）或來源不在名單：一律擋
        if self.headers.get("X-Rooms-Local") != "1" or not self._origin():
            self._send({"error": "forbidden"}, 403)
            return False
        return True

    def do_GET(self):
        if not self._allowed():
            return
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            if url.path == "/local/window":
                return self._send(window_state(parse_qs(url.query).get("session", [""])[0]))
            if url.path == "/local/doing":
                from rooms import doing
                return self._send(doing.tools(q.get("session", ""), q.get("have", "")))
            if url.path == "/local/busy":
                from rooms import doing
                return self._send(doing.busy(q.get("session", "")))
            if url.path == "/local/clipboard/sync":
                from rooms import clipwatch
                return self._send(clipwatch.view())
            if url.path == "/local/caps":
                return self._send(caps())
            if url.path == "/local/session":
                return self._send(session_view(q.get("sid", "")))
            if url.path == "/local/tools/status":
                ports = self.headers.get("X-Rooms-Tool-Ports")
                return self._send(tool_status(json.loads(ports)) if ports else tool_status())
            if url.path == "/local/tools/map":
                return self._send(tool_map(q.get("id", ""), self.headers.get("X-Rooms-Tool-Port")))
            if url.path == "/local/accounts":
                return self._send(accounts_view(q.get("force") == "1"))
            if url.path == "/local/keys":
                from rooms import keyswitch
                return self._send(keyswitch.view(q.get("check") == "1"))
            if url.path == "/local/loose":
                return self._send(loose([s for s in q.get("sids", "").split(",") if s]))
            if url.path == "/local/badges":
                return self._send(badges([s for s in q.get("sids", "").split(",") if s]))
            self._send({"error": "not found"}, 404)
        except ToolPortMismatch as exc:
            self._send({"error": str(exc)}, 400)
        except Exception as exc:
            self._send({"error": f"{type(exc).__name__}: {exc}"}, 500)

    def do_POST(self):
        if not self._allowed():
            return
        try:
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if urlparse(self.path).path == "/local/decide":
                return self._send({"ok": True, "result": decide(data)})
            if urlparse(self.path).path == "/local/owner_key":
                from rooms import owner_key
                return self._send({"key": owner_key.get(CORE)})
            if urlparse(self.path).path == "/local/folder":
                return self._send(open_folder(data.get("room_id", "")))
            if urlparse(self.path).path == "/local/clipboard":
                from rooms import clipwatch
                return self._send(clipwatch.write(data.get("text")))
            if urlparse(self.path).path == "/local/clipboard/sync":
                from rooms import clipwatch
                return self._send(clipwatch.set_enabled(data.get("on")))
            if urlparse(self.path).path == "/local/windows":
                return self._send(window_states(data.get("sessions")))
            if urlparse(self.path).path == "/local/open":
                return self._send(open_window(data.get("session", ""), data.get("account") or ""))
            if urlparse(self.path).path == "/local/new":
                return self._send(new_conversation(data.get("kind"), data.get("account") or "", data.get("cwd") or ""))
            if urlparse(self.path).path == "/local/chat":
                return self._send(open_chat(data.get("session", "")))
            if urlparse(self.path).path == "/local/open_after":
                return self._send(open_after(data.get("session", "")))
            if urlparse(self.path).path == "/local/tools/start":
                return self._send(start_tool(data.get("id", ""), self.headers.get("X-Rooms-Tool-Port")))
            if urlparse(self.path).path == "/local/accounts":
                from rooms import quota
                quota.upsert(data)
                return self._send(accounts_view())
            if urlparse(self.path).path == "/local/accounts/remove":
                from rooms import quota
                quota.remove(data.get("name", ""))
                return self._send(accounts_view())
            if urlparse(self.path).path == "/local/keys/switch":
                from rooms import keyswitch
                return self._send(keyswitch.switch(data.get("slot")))
            if urlparse(self.path).path == "/local/keys/add":
                from rooms import keyswitch
                return self._send(keyswitch.add(data.get("name"), data.get("key")))
            if urlparse(self.path).path == "/local/keys/replace":
                from rooms import keyswitch
                return self._send(keyswitch.replace(data.get("slot"), data.get("key")))
            if urlparse(self.path).path == "/local/keys/scan":
                from rooms import keyswitch
                threading.Thread(target=keyswitch.scan, daemon=True).start()
                return self._send({"started": True})
            if urlparse(self.path).path == "/local/tools/stop":
                return self._send(stop_tool(data.get("id", ""), self.headers.get("X-Rooms-Tool-Port")))
            if urlparse(self.path).path == "/local/tools/restart":
                return self._send(restart_tool(data.get("id", ""), self.headers.get("X-Rooms-Tool-Port")))
            self._send({"error": "not found"}, 404)
        except (ValueError, KeyError) as exc:
            self._send({"error": str(exc)}, 400)
        except Exception as exc:
            self._send({"error": f"{type(exc).__name__}: {exc}"}, 500)


def serve(port=PORT):
    i18n.follow(CORE)
    from rooms import clipwatch, keyswitch
    keyswitch.background()
    clipwatch.background()
    global _after_thread
    _after_thread = threading.Thread(target=_watch_open_after, daemon=True)   # 重啟前按過「做完自動開」的接著等
    _after_thread.start()
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    serve()
