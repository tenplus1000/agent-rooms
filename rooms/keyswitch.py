"""一個開關換掉所有專案用的 OpenRouter key。

設定都在這台機器自己的資料夾（ROOMS_KEYS_DIR，預設 ~/.config/agent-rooms/openrouter），不進 repo：
  key1、key2…   每把 key 一個檔（權限 600）；頁面上「＋」加的照號碼往下排
  replaced-<尾三碼>-<日期>  更換下來的舊 key（600）；還沒換到的地方靠它認出舊的
  names.json     {號碼: 名字}，使用者加 key 時取的名字；沒取就叫 keyN
  targets.json   {"hosts": {名字: {"via": [...ssh...], "scan": [資料夾...]}},
                  "targets": [{id, project, host, path, mode, restart, verify, note}],
                  "ignore": [{"match": 路徑正規式, "why": 為什麼不切}]}
  state.json     目前切到哪一把、哪些機器還沒補上
  keyinfo.json   每把 key 上次向 OpenRouter 問到的到期日與額度，用雜湊認 key，沒有 key 本身
對外（頁面）一律只有尾三碼。關機的機器記成待補，連得上時自動補。
"""
import datetime
import hashlib
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from rooms.i18n import tr
from rooms.identity import USER

HERE = os.path.dirname(os.path.abspath(__file__))
_lock = threading.Lock()
_status = {"at": 0, "rows": {}}
_scan_lock = threading.Lock()
RETRY_EVERY = 300
SCAN_EVERY = 86400
EXPIRY_MARKS = (3, 14)            # 到期前幾天各私訊一次，小的在前


def base():
    return os.path.expanduser(os.environ.get("ROOMS_KEYS_DIR", "~/.config/agent-rooms/openrouter"))


def _path(name):
    return os.path.join(base(), name)


def _read_json(name, default):
    try:
        with open(_path(name), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _write_json(name, data):
    tmp = _path(name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, _path(name))


def _slots():
    try:
        names = os.listdir(base())
    except OSError:
        return []
    return sorted((n[3:] for n in names if re.fullmatch(r"key[1-9][0-9]*", n)), key=int)


def keys():
    out = {}
    for slot in _slots():
        try:
            with open(_path("key" + slot), encoding="utf-8") as fh:
                value = fh.read().strip()
        except OSError:
            value = ""
        if value:
            out[slot] = value
    return out


def _retired():
    """更換下來的舊 key。關機的機器、名單外的地方可能還在用，要認得出來才換得掉、報得出來。"""
    current, out = set(keys().values()), []
    try:
        names = sorted(n for n in os.listdir(base()) if n.startswith("replaced-"))
    except OSError:
        return out
    for name in names:
        try:
            with open(_path(name), encoding="utf-8") as fh:
                value = fh.read().strip()
        except OSError:
            continue
        if value and value not in current and value not in out:
            out.append(value)
    return out


def _checked_key(key):
    key = (key or "").strip()
    if not re.fullmatch(r"sk-or-[A-Za-z0-9_-]{20,200}", key):
        raise ValueError(tr("看起來不是 OpenRouter key（sk-or- 開頭）"))
    return key


def configured():
    # 一把 key 沒得切；至少兩把、而且列了要換的地方，頁面才出現開關
    return len(keys()) >= 2 and os.path.exists(_path("targets.json"))


def add(name, key):
    """加一把 key：寫成下一個號碼的檔（600），名字記在 names.json。回頁面看的（只有尾三碼）。"""
    key, name = _checked_key(key), (name or "").strip()
    if len(name) > 40 or any(c in name for c in "\r\n\t"):
        raise ValueError(tr("名字太長或有換行"))
    with _lock:
        known = keys()
        if key in known.values():
            raise ValueError(tr("這把 key 已經在清單裡"))
        labels = _names()
        if name and name in {labels.get(s) or "key" + s for s in known}:
            raise ValueError(tr("名字跟現有的重複"))
        os.makedirs(base(), mode=0o700, exist_ok=True)
        slot = str(max(map(int, _slots()), default=0) + 1)
        fd = os.open(_path("key" + slot), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(key + "\n")
        if name:
            labels[slot] = name
            _write_json("names.json", labels)
    return view()


def _names():
    return {str(k): v for k, v in _read_json("names.json", {}).items() if isinstance(v, str)}


def _config():
    return _read_json("targets.json", {"hosts": {}, "targets": [], "ignore": []})


def _state():
    return _read_json("state.json", {"active": None, "pending": []})


# ── 到期日與額度：問 OpenRouter 這把 key 自己的狀態（不花錢）─────────────

def key_id(value):
    """認 key 用的代號：存檔、去重都用它，看不出 key 是什麼。"""
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def _ask_openrouter(value):
    """這把 key 的到期日與額度。不認得這把（401）回 {"refused": True}；連不上就丟例外。"""
    url = os.environ.get("ROOMS_OPENROUTER_URL", "").strip() or "https://openrouter.ai"
    req = urllib.request.Request(url.rstrip("/") + "/api/v1/key", headers={"Authorization": f"Bearer {value}"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))["data"]
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return {"refused": True}
        raise
    reset, limit, left = data.get("limit_reset"), data.get("limit"), data.get("limit_remaining")
    if limit is not None and left is None:           # 每天／每週／每月重算的上限，要扣的是這一段用掉的
        left = limit - (data.get(f"usage_{reset}" if reset else "usage") or 0)
    return {"expires_at": data.get("expires_at"), "limit": limit, "remaining": left, "reset": reset,
            "used_week": data.get("usage_weekly")}


def refresh_info():
    """每一把都問一次，存進 keyinfo.json。問不到的留著上次的數字、標 failed。"""
    known, before = keys(), _read_json("keyinfo.json", {})

    def one(value):
        try:
            got = _ask_openrouter(value)
            if got.get("refused"):                   # 過期的 key 問不到自己的到期日：留著上次問到的
                got = {**before.get(key_id(value), {}), **got}
                got.pop("failed", None)
            return {**got, "checked_at": time.time()}
        except Exception:
            return {**before.get(key_id(value), {}), "failed": True}

    with ThreadPoolExecutor(max_workers=max(1, len(known))) as pool:
        rows = dict(zip(map(key_id, known.values()), pool.map(one, known.values())))
    _write_json("keyinfo.json", rows)
    return rows


def _notify(text, once):
    """請核心私訊使用者。同一個 once 只會發一次，由核心記，這裡重跑、重啟都不會重複。"""
    core = os.environ.get("ROOMS_URL", "http://127.0.0.1:8775")
    body = json.dumps({"as": USER, "text": text, "once": once}).encode("utf-8")
    req = urllib.request.Request(core + "/api/notice", data=body, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        resp.read()


def warn_expiring(rows, now=None):
    now = time.time() if now is None else now
    labels = _names()
    for slot, value in keys().items():
        try:
            stamp = rows[key_id(value)]["expires_at"]
            ends = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if ends.tzinfo is None:
                ends = ends.replace(tzinfo=datetime.timezone.utc)
        except (KeyError, AttributeError, ValueError):
            continue                                 # 沒有到期日
        left = (ends.timestamp() - now) / 86400
        mark = next((m for m in EXPIRY_MARKS if left <= m), None)
        if mark is None:
            continue
        name, day = labels.get(slot) or "key" + slot, ends.astimezone().strftime("%Y-%m-%d %H:%M")
        text = tr("OpenRouter key「{0}」（…{1}）已經到期（{2}）。到左邊「管理 key」換一把。", name, value[-3:], day) if left <= 0 else \
            tr("OpenRouter key「{0}」（…{1}）剩 {2} 天到期（{3}）。到左邊「管理 key」換一把。", name, value[-3:], max(1, round(left)), day)
        try:
            _notify(text, f"key-expiry:{key_id(value)}:{stamp}:{mark}")
        except Exception:
            pass                                     # 核心沒開：明天掃描再試


def _run_on(host, module, payload, timeout):
    """把 module 加上參數經 stdin 送到那台機器跑；key 不會出現在任何命令列。"""
    via = (_config().get("hosts", {}).get(host) or {}).get("via") or []
    with open(os.path.join(HERE, module), encoding="utf-8") as fh:
        source = fh.read()
    program = f"{source}\nimport base64 as _b\nmain(json.loads(_b.b64decode('" + \
        __import__("base64").b64encode(json.dumps(payload).encode()).decode() + "')))\n"
    got = subprocess.run([*via, "python3", "-"], input=program, capture_output=True, text=True, timeout=timeout)
    if got.returncode:
        raise ConnectionError((got.stderr or tr("連不上")).strip().splitlines()[-1][:120] if got.stderr.strip() else tr("連不上"))
    return json.loads(got.stdout.strip().splitlines()[-1])


def _by_host(targets):
    groups = {}
    for target in targets:
        groups.setdefault(target.get("host") or "", []).append(target)
    return groups


def _collect(op, targets, active=None):
    known, old = list(keys().values()), _retired()
    active = active or keys().get(str(_state().get("active")))
    rows = {}

    def one(item):
        host, group = item
        payload = {"op": op, "keys": known, "old": old, "active": active, "targets": group}
        try:
            for row in _run_on(host, "keyagent.py", payload, 240 if op == "apply" else 25):
                rows[row["id"]] = row
            return host, True
        except Exception as exc:
            message = str(exc)[:120] or type(exc).__name__
            for target in group:
                rows[target["id"]] = {"id": target["id"], "offline": True, "tails": [], "problems": [message]}
            return host, False

    groups = _by_host(targets)
    with ThreadPoolExecutor(max_workers=max(1, len(groups))) as pool:
        reached = dict(pool.map(one, groups.items()))
    return rows, reached


# keyagent.py 送到各台機器上單獨跑，用不到字串表：它回的說明在這裡才換語言
AGENT_SAYS = ("檔案讀不到", "程式沒在跑", "容器沒有這個變數", "查不到：", "重啟沒做或失敗：", "檔案裡沒有認得的 key",
              "備用那把還是舊的")


def _say(text):
    for known in AGENT_SAYS:
        text = text.replace(known, tr(known))
    return text


def _public_rows(rows):
    conf, active = _config(), (keys().get(str(_state().get("active"))) or "")
    want = active[-3:]
    out = []
    for target in conf.get("targets", []):
        row = rows.get(target["id"]) or {}
        tails = row.get("tails") or []
        out.append({"id": target["id"], "project": target.get("project", ""), "host": target.get("host") or tr("這台"),
                    "path": target.get("path", ""), "note": target.get("note", ""), "tails": tails,
                    "offline": bool(row.get("offline")), "problems": [_say(p) for p in row.get("problems") or []],
                    "error": _say(row.get("error", "")), "ok": bool(want) and tails == [want] and not row.get("error")
                    and not row.get("stale_backup")})
    return out


def view(check=False):
    """給頁面看的：check=True 才真的連到各機器查（比較慢）。"""
    if not configured():
        return {"configured": False}
    state, known = _state(), keys()
    if check:
        asking = threading.Thread(target=refresh_info, daemon=True)
        asking.start()
        rows, _ = _collect("status", _config().get("targets", []))
        _status.update(at=time.time(), rows=rows)
        asking.join(10)
    scan, info, labels = _read_json("scan.json", {}), _read_json("keyinfo.json", {}), _names()
    return {"configured": True, "active": state.get("active"), "pending": state.get("pending", []),
            "switched_at": state.get("switched_at"),
            "keys": [{"slot": s, "tail": v[-3:], "name": labels.get(s) or "key" + s,
                      **info.get(key_id(v), {})} for s, v in known.items()],
            "targets": _public_rows(_status["rows"]), "checked": _status["at"], "scan": scan}


def _unfinished(targets, rows, reached):
    """還要再試的機器：連不上的，或有服務這次沒換成（例如有人正在用、先不重啟）。"""
    pending = {h for h, ok in reached.items() if not ok}
    pending |= {t.get("host") or "" for t in targets if (rows.get(t["id"]) or {}).get("error")}
    return sorted(pending)


def switch(slot):
    slot = str(slot)
    known = keys()
    if slot not in known:
        raise ValueError(tr("沒有這把 key"))
    with _lock:
        targets = _config().get("targets", [])
        state = _state()
        state.update(active=slot, switched_at=time.time(), pending=[])
        _write_json("state.json", state)
        rows, reached = _collect("apply", targets, known[slot])
        state["pending"] = _unfinished(targets, rows, reached)
        _write_json("state.json", state)
        _status.update(at=time.time(), rows=rows)
    return view()


def _keep_old(value):
    """舊的另存一份（600）；同一天換過同尾碼的就加編號，不蓋掉已有的。"""
    name, n = f"replaced-{value[-3:]}-{time.strftime('%Y%m%d')}", 1
    while True:
        try:
            fd = os.open(_path(name if n == 1 else f"{name}-{n}"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            n += 1
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(value + "\n")


def replace(slot, key):
    """換掉這一格的 key，再推到所有目標。用哪一格不變：換的是在用的，各處換成新的；換的是備用，各處的備用跟著換。"""
    slot, key = str(slot), _checked_key(key)
    try:
        refused = _ask_openrouter(key).get("refused")
    except Exception:                                # 連不上 OpenRouter 時照換
        refused = False
    if refused:
        raise ValueError(tr("OpenRouter 不認這把 key，沒有更換"))
    with _lock:
        known, state = keys(), _state()
        if slot not in known:
            raise ValueError(tr("沒有這把 key"))
        if key in known.values():
            raise ValueError(tr("這把 key 已經在清單裡"))
        if str(state.get("active")) not in known:
            raise ValueError(tr("還沒選過用哪一把。先點一把切換，再更換"))
        if key[-3:] in {v[-3:] for v in [*known.values(), *_retired()] if v != key}:
            raise ValueError(tr("這把的尾三碼跟現有或換下來的 key 一樣，分不出各處換了沒。請在 OpenRouter 重新產生一把"))
        _keep_old(known[slot])
        tmp = _path("key.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(key + "\n")
        os.replace(tmp, _path("key" + slot))
        targets = _config().get("targets", [])
        state["pending"] = sorted(_by_host(targets))     # 推到一半小幫手被關掉，下次啟動會接著補
        _write_json("state.json", state)
        rows, reached = _collect("apply", targets, keys()[str(state["active"])])
        state["pending"] = _unfinished(targets, rows, reached)
        _write_json("state.json", state)
        _status.update(at=time.time(), rows=rows)
    refresh_info()
    return view()


def retry_pending():
    """關機的機器一連得上就補切。"""
    if not configured():
        return
    with _lock:
        state = _state()
        pending, known = state.get("pending") or [], keys()
        if not pending or str(state.get("active")) not in known:
            return
        targets = [t for t in _config().get("targets", []) if (t.get("host") or "") in pending]
        rows, reached = _collect("apply", targets, known[str(state["active"])])
        state["pending"] = _unfinished(targets, rows, reached)
        _write_json("state.json", state)
        _status["rows"].update(rows)


def _outside(host, found, conf, tails):
    """掃到的、認得的 key，不在名單也不在略過清單裡的。"""
    listed = {os.path.expanduser(t["path"]) for t in conf.get("targets", [])
              if (t.get("host") or "") == host and t.get("path")}
    listed |= {t["path"] for t in conf.get("targets", []) if (t.get("host") or "") == host and t.get("path")}
    docker = {(t.get("verify") or {}).get("docker") for t in conf.get("targets", []) if (t.get("host") or "") == host}
    ignore = conf.get("ignore", [])

    def why(text):
        return next((rule["why"] for rule in ignore if re.search(rule["match"], text)), None)

    outside, skipped = [], 0
    store = base() + os.sep                    # 開關自己放 key 的地方
    for path, ft in found["files"].items():
        if path.startswith(store) or not set(ft) & tails or path in listed or any(path.endswith(p.lstrip("~")) for p in listed):
            continue
        if why(path):
            skipped += 1
        else:
            outside.append({"host": host or tr("這台"), "where": path, "tails": ft})
    for item in found["containers"]:
        label = tr("容器 {0} 的 {1}", item['name'], item['var'])
        if item["tail"] in tails and item["name"] not in docker:
            if why(label):
                skipped += 1
            else:
                outside.append({"host": host or tr("這台"), "where": label, "tails": [item["tail"]]})
    return outside, skipped


def scan():
    """每台機器掃一次，列出名單外的地方。只讀；可能要幾分鐘。"""
    if not configured() or not _scan_lock.acquire(blocking=False):
        return _read_json("scan.json", {})
    try:
        try:
            warn_expiring(refresh_info())
        except Exception:                            # 問額度出錯不能擋住掃描
            pass
        conf = _config()
        tails = {v[-3:] for v in [*keys().values(), *_retired()]}
        result = {"at": time.time(), "outside": [], "skipped": 0, "offline": [], "scanned": 0, "procs": {}}

        def one(item):
            host, spec = item
            return host, _run_on(host, "keyscan.py", {"roots": spec.get("scan") or ["~"]}, 1800)

        hosts = conf.get("hosts", {})
        with ThreadPoolExecutor(max_workers=max(1, len(hosts))) as pool:
            futures = {h: pool.submit(one, (h, s)) for h, s in hosts.items()}
        for host, future in futures.items():
            try:
                _, found = future.result()
            except Exception:
                result["offline"].append(host or tr("這台"))
                continue
            outside, skipped = _outside(host, found, conf, tails)
            result["outside"] += outside
            result["skipped"] += skipped
            result["scanned"] += found["scanned"]
            result["procs"][host or tr("這台")] = {t: n for t, n in found["procs"].items() if t in tails}
        _write_json("scan.json", result)
        return result
    finally:
        _scan_lock.release()


def background():
    """補切關機的機器；每天掃一次有沒有新的地方用到 key。"""
    def loop():
        while True:
            time.sleep(RETRY_EVERY)
            try:
                retry_pending()
                if time.time() - (_read_json("scan.json", {}).get("at") or 0) > SCAN_EVERY:
                    scan()
            except Exception:
                pass
    threading.Thread(target=loop, daemon=True).start()
