"""哪些對話此刻有視窗開著（給網頁的綠框和「開視窗」那顆鈕用）。

Claude：<帳號>/sessions/<pid>.json 記著開著的 claude 程式與對話 id；扣掉房間在背景跑的 claude -p。
Codex：視窗有兩種。
- 接在帳號背景服務上的（房間開的視窗、`codex resume` 都是）：服務只在有人看著時把對話留在記憶體裡，
  沒人看就卸掉，所以問服務 thread/loaded/list。閒著還載入著＝有視窗；正在跑的可能是房間送進去的那一輪，
  這時要這個帳號真的有接著這個對話的 codex 視窗程式才算（看指令列 `resume <對話 id>`；看不出接哪個的，算可能是它）。
- 沒接服務、自己跑的：程式自己開著對話的紀錄檔（rollout-…-<對話 id>.jsonl）。
"""
import glob
import json
import os
import re
import sys

from rooms import procs

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
THREAD = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
ROLLOUT = re.compile(rf"rollout-.*-({THREAD})\.jsonl$")


def _alive(info):
    """sessions/<pid>.json 說的那個程式還在不在。"""
    pid = info.get("pid")
    if not procs.alive(pid):
        return False
    # Linux 上 procStart 跟啟動時間對得上才算（pid 可能被重用）；macOS 只看 pid 還在
    started = procs.start_time(pid) if procs.LINUX else None
    return not info.get("procStart") or started is None or str(info["procStart"]) == started


def claude_status(homes, session):
    """開著這個對話的 claude 程式現在的狀態（busy、idle、shell…；舊版沒寫就是空字串），視窗和背景跑的 claude -p 都算；沒有程式開著回 None。"""
    for path in [p for home in homes for p in glob.glob(os.path.join(home, "sessions", "*.json"))]:
        try:
            with open(path, encoding="utf-8") as fh:
                info = json.load(fh)
            if info.get("sessionId") == session and _alive(info):
                return info.get("status") or ""
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return None


def claude_open(homes, background=()):
    """有 claude 程式開著的對話 id。background：房間在背景跑的 claude -p 的 pid，不算視窗。"""
    found = set()
    for path in [p for home in homes for p in glob.glob(os.path.join(home, "sessions", "*.json"))]:
        try:
            with open(path, encoding="utf-8") as fh:
                info = json.load(fh)
            if info.get("sessionId") and info.get("pid") not in background and _alive(info):
                found.add(info["sessionId"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    # 剛開的視窗停在啟動畫面時還沒登記，但程式已經在了
    for pid, args in procs.all_args():
        if pid in background or not any(a.endswith("claude") for a in args[:2]) or "--resume" not in args:
            continue
        at = args.index("--resume")
        if at + 1 < len(args):
            found.add(args[at + 1])
    return found


def codex_service(args):
    """這個 codex 程式是背景服務（codex app-server …），不是視窗。只看子指令、不看執行檔在哪：
    房間開的視窗跟服務用同一個執行檔（paths.codex_bin，在 packages/app-server-daemon 底下）。"""
    return "app-server" in (args or ())


def _resumed(args):
    """視窗指令列 `codex resume <對話 id>` 的那個 id；看不出來回 None。"""
    after = args[args.index("resume") + 1:] if "resume" in args else []
    return next((a for a in after if re.fullmatch(THREAD, a)), None)


def _codex_windows():
    """codex 視窗程式（不含背景服務）：[(pid, CODEX_HOME 或 None, 指令列)]。"""
    out = []
    for pid, args in procs.all_args():
        exe = os.path.basename(args[0]) if args else ""
        if exe != "codex" or codex_service(args):
            continue
        env = procs.environ(pid)
        out.append((pid, (env or {}).get("CODEX_HOME") if env is not None else None, args))
    return out


def codex_watched(session):
    """有沒有 codex 視窗可能正開著這個對話；看不出接哪個對話的視窗也算。"""
    return any(_resumed(args) in (None, session) for _, _, args in _codex_windows())


def _loaded_threads(home):
    """這個帳號背景服務載入著的對話：{對話 id: thread/read 給的資料，讀不到是 None}；服務沒開回 {}。"""
    sock = os.path.join(home, "app-server-control", "app-server-control.sock")
    if not os.path.exists(sock):
        return {}
    bridge = os.path.join(HERE, "adapters", "codex_cli")
    if bridge not in sys.path:
        sys.path.insert(0, bridge)
    import cli_bridge
    try:
        ws = cli_bridge.WS(sock, 10)
        try:
            ws.call("initialize", {"clientInfo": {"name": "agent-rooms-windows", "version": "1.0"}})
            ws.send({"jsonrpc": "2.0", "method": "initialized"})
            got = {}
            for tid in ws.call("thread/loaded/list", {}).get("data") or []:
                try:
                    got[tid] = ws.call("thread/read", {"threadId": tid, "includeTurns": False})["thread"]
                except Exception:
                    got[tid] = None
            return got
        finally:
            ws.close()
    except Exception:
        return {}


def _loaded(home):
    """這個帳號背景服務載入著的對話：{對話 id: 狀態}；服務沒開回 {}。"""
    return {tid: ((thread or {}).get("status") or {}).get("type") or "unknown" for tid, thread in _loaded_threads(home).items()}


def codex_loaded_in(home):
    """這個帳號背景服務載入著的對話各在哪個資料夾：{對話 id: cwd 或 ""}。"""
    return {tid: (thread or {}).get("cwd") or "" for tid, thread in _loaded_threads(home).items()}


def codex_open(homes, default_home=None):
    """有視窗開著的 Codex 對話 id。"""
    default_home = os.path.realpath(default_home or os.path.expanduser("~/.codex"))
    windows = _codex_windows()
    shown = {}                  # {帳號資料夾: 各視窗接的對話 id（看不出來的是 None）}
    for _, home, args in windows:
        shown.setdefault(os.path.realpath(home) if home else default_home, set()).add(_resumed(args))
    found = set()
    for home in homes:
        loaded = _loaded(home)
        # 看不出接哪個對話的視窗：沒寫 id，或寫的那個已經沒載入（在視窗裡換到別的對話了）
        here = shown.get(os.path.realpath(home), set())
        unsure = any(tid not in loaded for tid in here)
        for tid, status in loaded.items():
            # 閒著還載入著＝有人看著；正在跑的可能只是房間送進去的那一輪，要有視窗接著它（或看不出接哪個）才算
            if status != "active" or tid in here or unsure or not procs.LINUX:
                found.add(tid)
    # 沒接背景服務、自己跑的視窗：它開著那個對話的紀錄檔
    pids = {pid for pid, _, _ in windows}
    for pid, path in _open_files(pids):
        m = ROLLOUT.search(path)
        if m:
            found.add(m.group(1))
    return found


def codex_running(homes):
    """背景服務裡正在跑一輪的 Codex 對話 id（房間開的成員沒有視窗，跑的時候也算在線上）。"""
    return {tid for home in homes for tid, status in _loaded(home).items() if status == "active"}


def _open_files(pids):
    """這些程式開著的檔案：[(pid, 路徑)]。"""
    if not pids:
        return []
    if not procs.LINUX:
        return [(p, path) for p, path in _lsof() if p in pids]
    rows = []
    for pid in pids:
        fd_dir = f"/proc/{pid}/fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:                    # 列出來之後才關掉的檔（例如 listdir 自己用的那個）讀不到：跳過那一個就好
                rows.append((pid, os.readlink(os.path.join(fd_dir, fd))))
            except OSError:
                continue
    return rows


def _lsof():
    import subprocess
    try:
        out = subprocess.run(["lsof", "-nP", "-Fpn"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    rows, pid = [], None
    for line in out.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid:
            rows.append((pid, line[1:]))
    return rows
