"""帳號額度：這台機器上有哪些 Claude／Codex 帳號、各自的 5 小時與 7 天用量。

帳號清單存在 ~/.config/agent-rooms/accounts.json（每台機器自己的，畫面上可以加、改、刪）。
沒有這個檔時自動找：~/.claude 與 ~/.claude-*（有登入檔的）、~/.codex 與 ~/.codex-*；
ROOMS_CLAUDE_HOMES／ROOMS_CODEX_HOMES 裡取的名字優先用。

用量只讀、不叫模型：
- Claude：拿那個帳號登入檔（Linux／WSL 是資料夾裡的 .credentials.json；macOS 存在鑰匙圈，見 _keychain_service）裡的 token 問 api.anthropic.com/api/oauth/usage。登入檔裡的通行碼大約 8 小時到期，
  帳號閒著就不會換新（登入本身沒過期）：到期了先跑一次 `claude auth status` 讓 claude 自己換新，不動登入檔。
- Codex：開那個帳號的 `codex app-server` 問 account/rateLimits/read。
結果存在 ~/.cache/agent-rooms/usage.json，所有程式共用（畫面、命令列、轉送程式不會各問各的）；
Claude 10 分鐘、Codex 5 分鐘內不重問。用量網址查太頻繁會回 429：這時照舊顯示上次查到的數字並註明時間，
隔 10、20、40… 分鐘（最多 1 小時）再試。token 只在這台機器上用，不印、不存。

登入到期（要本人重新登入）跟被限流分開：額度欄直接寫要怎麼登入，之後不問用量網址、不叫 claude，
等登入檔改了才重查。判斷照登入檔（Claude 的 loginEnded、refreshTokenExpiresAt、通行碼被清掉），
或換新之後伺服器還是不認（401；Codex 另外看它叫人重新登入的訊息）。
"""
import fcntl
import hashlib
import re
import json
import os
import select
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from rooms import paths
from rooms.i18n import tr

CONFIG = Path(os.environ.get("ROOMS_ACCOUNTS_FILE", "").strip() or os.path.expanduser("~/.config/agent-rooms/accounts.json"))
WARN = 80            # 預設提醒線（%）：5 小時額度到這裡就提醒先停
CACHE_SECONDS = {"claude": 600, "codex": 300}
BACKOFF = 600         # 被限流後第一次等多久再試，之後加倍
BACKOFF_MAX = 3600
CACHE = Path(os.path.expanduser("~/.cache/agent-rooms/usage.json"))
_lock = threading.Lock()


def _env_names(var, default):
    names = {}
    for entry in (os.environ.get(var, "").strip() or default).split(":"):
        name, sep, path = entry.strip().partition("=")
        if not sep:
            name, path = "", name
        if path:
            names[os.path.realpath(os.path.expanduser(path))] = name
    return names


def detect():
    """沒設定過時，這台機器上找得到的帳號（每個人不一樣）。"""
    home = Path.home()
    found = []
    claude_names = _env_names("ROOMS_CLAUDE_HOMES", "~/.claude")
    codex_names = _env_names("ROOMS_CODEX_HOMES", "~/.codex")
    seen = set()
    for kind, base, login, names in (("claude", ".claude", ".credentials.json", claude_names),
                                     ("codex", ".codex", "auth.json", codex_names)):
        for d in [home / base] + sorted(home.glob(base + "-*")):
            real = os.path.realpath(d)
            if real in seen or not ((d / login).is_file() or (kind == "claude" and _in_keychain(d))
                                    or (kind == "codex" and _codex_keyring(d))):
                continue
            seen.add(real)
            name = names.get(real) or (kind if d.name == base else d.name.lstrip("."))
            found.append({"name": name, "kind": kind, "home": str(d), "warn": WARN})
    return found


def accounts():
    try:
        rows = json.loads(CONFIG.read_text(encoding="utf-8"))
        if isinstance(rows, list):
            return rows
    except (OSError, ValueError):
        pass
    return detect()


def save(rows):
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(CONFIG)


def upsert(row):
    """加或改一個帳號（照名字）。"""
    name = (row.get("name") or "").strip()
    kind = row.get("kind")
    home = os.path.expanduser((row.get("home") or "").strip())
    if not name or kind not in ("claude", "codex") or not home:
        raise ValueError(tr("帳號要有名字、種類（claude／codex）和資料夾"))
    rows = [r for r in accounts() if r["name"] != name]
    warn = row.get("warn")
    rows.append({"name": name, "kind": kind, "home": home, "warn": int(warn) if str(warn or "").strip() else WARN})
    save(rows)
    return rows


def remove(name):
    rows = [r for r in accounts() if r["name"] != name]
    save(rows)
    return rows


TOKENS = Path(os.path.expanduser(os.environ.get("ROOMS_CLAUDE_TOKENS", "~/.config/claude-tokens")))


def claude_token_file(home):
    """這個 Claude 帳號資料夾的長效 token 檔（`claude setup-token` 拿到的，約一年）：~/.claude → claude.token、
    ~/.claude-accountN → claudeN.token。沒有就回 None，照舊用登入檔。內容不印、不寫進紀錄。"""
    base = Path(home).name
    m = re.fullmatch(r"\.claude(?:-account(\d+))?", base)
    if not m:
        return None
    path = TOKENS / f"claude{m.group(1) or ''}.token"
    return path if path.is_file() else None


def claude_token(home):
    path = claude_token_file(home)
    try:
        return path.read_text(encoding="utf-8").strip() or None if path else None
    except OSError:
        return None


def _keychain_service(home):
    """macOS 上 claude 把登入存在鑰匙圈，不寫 .credentials.json。項目名稱是「Claude Code-credentials」；
    用 CLAUDE_CONFIG_DIR 指到別的資料夾的帳號，名稱後面多一段「-」加那個資料夾路徑的 sha256 前 8 碼。"""
    if os.path.realpath(home) == os.path.realpath(os.path.expanduser("~/.claude")):
        return ["Claude Code-credentials"]
    names = []
    for form in (str(home), os.path.expanduser(str(home)), os.path.realpath(home)):
        name = "Claude Code-credentials-" + hashlib.sha256(form.encode("utf-8")).hexdigest()[:8]
        if name not in names:
            names.append(name)
    return names


def _security(*args):
    try:
        out = subprocess.run(["/usr/bin/security", *args], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


def _in_keychain(home):
    """這個資料夾的帳號在鑰匙圈裡有登入嗎（只看有沒有這個項目，不讀內容，所以不會跳出授權視窗）。"""
    return paths.system() == "darwin" and any(_security("find-generic-password", "-s", n) is not None
                                            for n in _keychain_service(home))


def _codex_keyring(home):
    """Codex 設成把登入存在系統鑰匙圈（cli_auth_credentials_store = "keyring"）時資料夾裡沒有 auth.json。"""
    try:
        text = (Path(home) / "config.toml").read_text(encoding="utf-8")
    except OSError:
        return False
    return bool(re.search(r'^\s*cli_auth_credentials_store\s*=\s*"(keyring|auto)"', text, re.M))


def _claude_creds(home):
    """登入資料裡的 claudeAiOauth。有 .credentials.json 就讀它；macOS 沒有時讀鑰匙圈
    （第一次讀時 macOS 會問要不要讓 python 讀這個項目，按「永遠允許」）。內容不印、不存。"""
    path = Path(home) / ".credentials.json"
    if path.is_file() or paths.system() != "darwin":
        return json.loads(path.read_text(encoding="utf-8"))["claudeAiOauth"]
    for name in _keychain_service(home):
        got = _security("find-generic-password", "-s", name, "-w")
        if got:
            return json.loads(got)["claudeAiOauth"]
    raise OSError("no login")


def claude_bin():
    """claude 執行檔：系統服務的 PATH 常常沒有使用者裝程式的位置，所以常見的位置也找（見 paths.find_bin）。"""
    return paths.find_bin("claude", "ROOMS_CLAUDE_BIN")


def _claude_refresh(home):
    """通行碼到期：讓 claude 自己換新，我們不寫登入檔（換新、輪替、上鎖都交給 claude）。

    先試 `claude auth status`（舊版會順手換新、不耗額度）。2.1.33x 起它不再換新，登入檔停在過期的通行碼，
    沒開那個帳號的視窗時額度就一直查不到（2026-12-04 claude2）。還沒換新時改送一則最小的 Haiku 請求：
    claude 送請求前會自己換新並寫回登入檔。不存對話、不跑 hook、不給工具，只在通行碼到期時才送（約 8 小時一次）。"""
    exe = claude_bin()
    if not exe:
        return False
    env = dict(os.environ, ROOMS_DISPATCHED="1")
    if os.path.realpath(home) != os.path.realpath(os.path.expanduser("~/.claude")):
        env["CLAUDE_CONFIG_DIR"] = home
    try:
        subprocess.run([exe, "auth", "status"], env=env, capture_output=True, timeout=60)
        if not _expiring(home):
            return True
        subprocess.run([exe, "-p", ".", "--model", "haiku", "--max-turns", "1", "--tools", "",
                        "--no-session-persistence", "--settings", '{"disableAllHooks":true}'],
                       env=env, cwd=tempfile.gettempdir(), capture_output=True, timeout=120)
        return True
    except Exception:
        return False


def _expiring(home, margin=60):
    try:
        expires = _claude_creds(home).get("expiresAt")
    except (OSError, ValueError, KeyError):
        return True
    return bool(expires) and expires / 1000 < time.time() + margin


def _login_over(creds):
    """登入資料本身就看得出要重新登入：claude 記了 loginEnded、換新用的通行碼過期了、或通行碼已經清掉。"""
    renew_until = creds.get("refreshTokenExpiresAt")
    return bool(creds.get("loginEnded")) or not creds.get("accessToken") or bool(renew_until and renew_until / 1000 <= time.time())


def _claude_login_over(home):
    try:
        return _login_over(_claude_creds(home))
    except (OSError, ValueError, KeyError):
        return False            # 讀不到登入資料：留給 _claude 回「沒有登入」


def _login_stamp(kind, home):
    """登入資料改過沒有：登入檔的修改時間。Claude 在 macOS 沒有檔（存在鑰匙圈），拿登入資料裡的到期欄位代替。"""
    try:
        return (Path(home) / (".credentials.json" if kind == "claude" else "auth.json")).stat().st_mtime_ns
    except OSError:
        pass
    if kind != "claude":
        return None
    try:
        creds = _claude_creds(home)
    except (OSError, ValueError, KeyError):
        return None
    return json.dumps([creds.get(k) for k in ("expiresAt", "refreshTokenExpiresAt", "loginEnded")])


def _short(path):
    """指令裡的資料夾：在家目錄底下寫成 ~/…，有空白之類的字就整個加引號。"""
    home = str(Path.home())
    if path.startswith(home + os.sep) and shlex.quote(path[len(home) + 1:]) == path[len(home) + 1:]:
        return "~" + path[len(home):]
    return shlex.quote(path)


def login_again(account):
    """登入到期時額度欄寫的話：照這個帳號的資料夾給指令。"""
    kind, home = account.get("kind", "claude"), account["home"]
    default = os.path.realpath(home) == os.path.realpath(os.path.join(Path.home(), "." + kind))
    if kind == "codex":
        command = "codex login" if default else f"CODEX_HOME={_short(home)} codex login"
        return tr("這個帳號的登入到期了，要重新登入：在終端機跑 {0}", command)
    if default:
        return tr("這個帳號的登入到期了，要重新登入：開一個 claude 視窗打 /login")
    name = account.get("name") or Path(home).name.lstrip(".")
    return tr("這個帳號的登入到期了，要重新登入：開一個 {0} 視窗（{1}）打 /login", name, f"CLAUDE_CONFIG_DIR={_short(home)} claude")


def _claude(home):
    try:
        creds = _claude_creds(home)
    except (OSError, ValueError, KeyError):
        return {"error": tr("這個帳號沒有登入（找不到登入檔）")}
    if _login_over(creds):
        return {"ended": True}
    renewed = False             # 這一次叫過 claude 換新了沒：一次只叫一回
    if creds.get("expiresAt") and creds["expiresAt"] / 1000 < time.time() + 60:
        if not _claude_refresh(home):
            return {"error": tr("通行碼到期了，但這台找不到 claude 程式來換新（可以設 ROOMS_CLAUDE_BIN）"), "plan": creds.get("subscriptionType")}
        renewed = True
        try:
            creds = _claude_creds(home)
        except (OSError, ValueError, KeyError):
            return {"error": tr("這個帳號沒有登入（找不到登入檔）")}
        if _login_over(creds):      # 換新時 claude 發現登入到期，會清掉通行碼、記上 loginEnded
            return {"ended": True}

    def ask(token):
        req = urllib.request.Request("https://api.anthropic.com/api/oauth/usage", headers={
            "Authorization": "Bearer " + token, "anthropic-beta": "oauth-2025-04-20", "User-Agent": "agent-rooms"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    try:
        try:
            got = ask(creds["accessToken"])
        except urllib.error.HTTPError as exc:
            if exc.code != 401 or renewed:
                raise
            _claude_refresh(home)          # 時間還沒到就被拒：一樣讓 claude 換新再問一次
            creds = _claude_creds(home)
            if _login_over(creds):
                return {"ended": True}
            got = ask(creds["accessToken"])
    except urllib.error.HTTPError as exc:
        if exc.code == 401:                # 換新過了還是不認
            return {"ended": True}
        if exc.code == 429:
            return {"error": tr("查太頻繁，被用量網址擋了"), "limited": True, "plan": creds.get("subscriptionType")}
        return {"error": tr("問不到用量：HTTP {0}", exc.code), "plan": creds.get("subscriptionType")}
    except Exception as exc:
        return {"error": tr("問不到用量：{0}", type(exc).__name__), "plan": creds.get("subscriptionType")}

    def win(w):
        return {"used": w.get("utilization"), "resets_at": w.get("resets_at")} if isinstance(w, dict) else None
    return {"five_hours": win(got.get("five_hour")), "week": win(got.get("seven_day")), "plan": creds.get("subscriptionType")}


def _codex(home, timeout=20):
    if not (Path(home) / "auth.json").is_file() and not _codex_keyring(home):
        return {"error": tr("這個帳號沒有登入（找不到登入檔）")}
    exe = paths.codex_bin(home)
    try:
        p = subprocess.Popen([exe, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, env=dict(os.environ, CODEX_HOME=home), text=True)
    except OSError as exc:
        return {"error": tr("開不了 codex：{0}", exc)}
    try:
        def send(obj):
            p.stdin.write(json.dumps(obj) + "\n")
            p.stdin.flush()
        send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "agent-rooms", "version": "1"}}})
        send({"method": "initialized"})
        send({"id": 2, "method": "account/rateLimits/read"})
        end = time.time() + timeout
        while time.time() < end:
            ready, _, _ = select.select([p.stdout], [], [], end - time.time())
            if not ready:
                break
            line = p.stdout.readline()
            if not line:
                break
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") != 2:
                continue
            if "error" in msg:
                said = str(msg["error"].get("message") or msg["error"])
                # codex 自己換新過了還是不行：叫人重新登入、說沒有帳號、或伺服器回 401
                if any(sign in said.lower() for sign in ("sign in again", "codex account authentication required", "401 unauthorized")):
                    return {"ended": True}
                return {"error": said[:200]}
            rl = (msg.get("result") or {}).get("rateLimits") or {}

            def win(w):
                if not isinstance(w, dict):
                    return None
                at = w.get("resetsAt")
                return {"used": w.get("usedPercent"), "mins": w.get("windowDurationMins"),
                        "resets_at": __import__("datetime").datetime.fromtimestamp(at).astimezone().isoformat() if isinstance(at, (int, float)) else at}
            windows = [w for w in (win(rl.get("primary")), win(rl.get("secondary"))) if w]
            return {"five_hours": next((w for w in windows if (w["mins"] or 0) == 300), None),
                    "week": next((w for w in windows if (w["mins"] or 0) >= 1440 * 6), None), "plan": rl.get("planType")}
        return {"error": tr("codex 沒有回應")}
    finally:
        try:
            p.kill()
            p.wait(timeout=5)
        except Exception:
            pass


def _hhmm(ts):
    return time.strftime("%H:%M", time.localtime(ts))


def _load():
    try:
        return json.loads(CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_entry(key, entry):
    with _lock, open(str(CACHE) + ".lock", "w") as lockf:
        fcntl.flock(lockf, fcntl.LOCK_EX)
        cache = _load()
        cache[key] = entry
        tmp = CACHE.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        tmp.replace(CACHE)


def usage(account, force=False):
    """{five_hours: {used, resets_at}, week: {...}, plan, checked} 或 {error}。

    查不到時（被限流、暫時連不上）有上次查到的就回那份，加上 stale（說明是幾點的、為什麼）。
    force（畫面的 ↻）不等快取時間，但被限流的等待照樣要等。
    """
    key, kind = account["home"], account.get("kind", "claude")
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    slot = CACHE.parent / ("usage-" + "".join(c if c.isalnum() else "_" for c in key) + ".lock")
    with open(slot, "w") as lockf:
        fcntl.flock(lockf, fcntl.LOCK_EX)    # 同一個帳號同時只有一個程式在問；其他人等它問完讀同一份
        entry = _load().get(key) or {}
        good, now = entry.get("good"), time.time()

        def from_good(why):
            return dict(good, stale=tr("{0}；這是 {1} 查到的", why, _hhmm(good['checked']))) if good else {"error": why, "checked": now}

        def ended():
            """只記登入資料的版本：上次的數字、被限流的等待都丟掉，重新登入後馬上查。"""
            stamp = _login_stamp(kind, key)
            _save_entry(key, {} if stamp is None else {"ended": stamp})
            return {"error": login_again(account), "checked": now}
        if good and not force and now - good["checked"] < CACHE_SECONDS.get(kind, 300):
            return good
        if kind == "claude" and _claude_login_over(key):
            return ended()
        if "ended" in entry:
            # Codex 問一次不叫模型，按 ↻ 可以重問；Claude 重問可能要叫 claude 換新，只等登入檔改
            if entry["ended"] == _login_stamp(kind, key) and not (force and kind == "codex"):
                return {"error": login_again(account), "checked": now}
            entry = {}
        if now < entry.get("retry_at", 0):
            return from_good(tr("查太頻繁被擋，{0} 再查", _hhmm(entry['retry_at'])))
        out = _claude(key) if kind == "claude" else _codex(key)
        if out.get("ended"):
            return ended()
        out["checked"] = now
        if not out.get("error"):
            entry, result = {"good": out}, out
        elif out.get("limited"):
            fails = entry.get("fails", 0) + 1
            entry = dict(entry, fails=fails, retry_at=now + min(BACKOFF_MAX, BACKOFF * 2 ** (fails - 1)))
            result = from_good(tr("查太頻繁被擋，{0} 再查", _hhmm(entry['retry_at'])))
        else:
            result = from_good(out["error"]) if good else out
        _save_entry(key, entry)
        return result


def all_usage(force=False):
    rows = []
    threads = []
    for acc in accounts():
        row = dict(acc)
        rows.append(row)
        t = threading.Thread(target=lambda r=row: r.update(usage=usage(r, force)), daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join(timeout=30)
    return rows


def when(iso):
    """重置時間換成這台機器的時區：今天的只寫幾點，其他寫月日。"""
    import datetime
    try:
        t = datetime.datetime.fromisoformat(str(iso).replace("Z", "+00:00")).astimezone()
    except ValueError:
        return ""
    return t.strftime("%H:%M") if t.date() == datetime.date.today() else t.strftime("%m-%d %H:%M")


def line(row):
    """給命令列看的一行。"""
    u = row.get("usage") or {}
    if u.get("error"):
        return tr("{0}（{1}）：{2}", row['name'], row['kind'], u['error'])
    note = tr("（{0}）", u['stale']) if u.get("stale") else (tr("（{0} 查的）", _hhmm(u['checked'])) if u.get("checked") else "")

    def part(label, w):
        if not w or w.get("used") is None:
            return f"{label} ?"
        at = when(w.get("resets_at"))
        return f"{label} {w['used']:.0f}%" + (tr("（{0} 重置）", at) if at else "")
    flag = tr("　⚠ 到提醒線了") if ((u.get("five_hours") or {}).get("used") or 0) >= row.get("warn", WARN) else ""
    return tr("{0}（{1}）：{2}、{3}{4}{5}", row['name'], row['kind'], part(tr('5 小時'), u.get('five_hours')), part(tr('7 天'), u.get('week')), flag, note)


def wake_lines():
    """常駐叫醒摘要附的額度表：跟 room quota 同一份，一個帳號一行。吃快取（每行寫著幾點查的），定時檢查才不會把用量網址問到被擋。
    查不到就把原因寫成一行，不能讓叫醒停下來。"""
    try:
        return [line(r) for r in all_usage()] or [tr("這台機器上沒有設定帳號")]
    except Exception as error:          # noqa: BLE001
        return [tr("查不到額度：{0}", error)]


if __name__ == "__main__":
    for r in all_usage(force=True):
        print(line(r))
