"""成員這一輪正在做什麼：讀它自己的對話紀錄（Claude 的 transcript、Codex 的 rollout），整理成像 CLI 那樣一步一行的清單。
每一步另外帶全文（full）和工具開始的時間（since）；busy 說它手上正在跑哪條指令、跑了多久、平常要多久。

只讀。給私訊對話框的「正在回答」點開看用，由本機小幫手提供（紀錄檔在使用者的電腦上，容器裡的核心碰不到）。
紀錄檔可以到幾百 MB，每次都從檔尾往回讀，讀到這一輪的開頭就停；檔案沒變就用上次的結果。
"""
import datetime
import json
import os
import re
import statistics
import time

from rooms.i18n import tr

BLOCK = 256 * 1024
READ_LIMIT = 12 * 1024 * 1024     # 這一輪很長（或夾了大圖）時最多往回讀這麼多，更早的只說「前面還有」
CLIP = 200                        # 每一步縮成一行時最多幾個字
FULL = 8000                       # 點開看全文時最多幾個字，再長就寫還有幾個字沒列
SHOW = 80                         # 最多給最近幾步
USUAL_OF = 5                      # 估時看同一條指令最近幾次
PATH_TTL = 30                     # 找紀錄檔要翻好幾個帳號的資料夾，找到後這幾秒內不重找

_paths, _cache, _usual = {}, {}, {}


def lines_back(path, limit=READ_LIMIT):
    """從檔尾一行一行往回給（bytes）；超過 limit 就停。最後一行還沒寫完（沒有換行）也給，讀不懂的由呼叫的人略過。"""
    with open(path, "rb") as fh:
        pos = fh.seek(0, os.SEEK_END)
        floor, parts = max(0, pos - limit), []
        while pos > floor:
            size = min(BLOCK, pos - floor)
            pos -= size
            fh.seek(pos)
            head, *rest = fh.read(size).split(b"\n")
            if not rest:                          # 整塊都在同一行裡（大圖）：先收著，不要一直重接
                parts.append(head)
                continue
            yield rest.pop() + b"".join(reversed(parts))
            yield from reversed(rest)
            parts = [head]
        if pos == 0 and parts:
            yield b"".join(reversed(parts))


def brief(value, clip=CLIP):
    """壓成一行、太長就截斷。"""
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False)
    text = " ".join(value[:clip * 20].split())
    return text if len(text) <= clip else text[:clip] + "…"


# 工具參數裡最能說明在做什麼的那一個（照順序找第一個有的）；都沒有就整包參數
MAIN_ARG = ("command", "cmd", "file_path", "notebook_path", "path", "pattern", "query", "url", "skill", "description", "prompt", "text")


def main_arg(given):
    if not isinstance(given, dict):
        return given if isinstance(given, str) else json.dumps(given, ensure_ascii=False) if given else ""
    for key in MAIN_ARG:
        if isinstance(given.get(key), str) and given[key].strip():
            return given[key]
    rest = {k: v for k, v in given.items() if k != "session"}      # 房間工具都帶自己的 session，不用顯示
    return json.dumps(rest, ensure_ascii=False) if rest else ""


def epoch(stamp):
    """紀錄檔裡的時間轉成秒；沒寫或看不懂回 None。"""
    try:
        return datetime.datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def step(kind, raw, name="", state="done", since=None):
    """kind：tool／text／think；state：run 還在跑、done 跑完、bad 出錯（只有工具用）。
    text 是壓成一行的短版；full 是原樣的全文，跟短版一樣就不帶；since 是工具開始或文字寫入的時間。"""
    text, full = brief(raw), raw.strip()
    out = {"kind": kind, "name": name, "text": text, "state": state}
    if full != text:
        out["full"] = full if len(full) <= FULL else full[:FULL] + tr("…（後面還有 {0} 個字沒有列出）", len(full) - FULL)
    if since:
        out["since"] = since
    return out


def claude_turn(rows):
    """rows：由新到舊的紀錄。回 (還在跑嗎, 步驟由舊到新, 有沒有讀到這一輪的開頭)。同一輪的 user 列有同一個 promptId。
    assistant 列沒有 promptId，往回讀到上一輪才知道越界了，所以記住這一輪最早的 user 列（mark），越過它多收的丟掉。"""
    steps, results, turn, running, whole, mark = [], {}, None, None, False, 0
    for row in rows:
        kind = row.get("type")
        if row.get("isSidechain") or row.get("parent_tool_use_id") or (row.get("message") or {}).get("model") == "<synthetic>":
            continue
        if kind == "system" and row.get("subtype") == "turn_duration":
            if running is None:
                return False, [], True
            whole = True                          # 上一輪結束的地方
            break
        content = (row.get("message") or {}).get("content")
        if kind == "user":
            running = True if running is None else running
            blocks = content if isinstance(content, list) else []
            answers = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_result"]
            asked = not answers and not row.get("isMeta")
            prompt = row.get("promptId")
            if turn and prompt and prompt != turn and not answers and not row.get("isCompactSummary") and not row.get("turnPromptId"):
                whole = True
                break
            turn, mark = turn or prompt, len(steps)
            for b in answers:
                results[b.get("tool_use_id")] = "bad" if b.get("is_error") else "done"
            if asked and (not prompt or row.get("turnPromptId") and not row.get("isCompactSummary")):              # 舊版紀錄沒有 promptId：使用者講的那一句就是開頭
                whole = True
                break
        elif kind == "assistant" and isinstance(content, list):
            if running is None:
                ended = (row.get("message") or {}).get("stop_reason") == "end_turn" and any(b.get("type") == "text" for b in content)
                if ended:
                    return False, [], True
                running = True
            for b in reversed(content):
                if b.get("type") == "tool_use":
                    steps.append(step("tool", main_arg(b.get("input")), str(b.get("name") or ""), results.get(b.get("id"), "run"), epoch(row.get("timestamp"))))
                elif b.get("type") == "text" and str(b.get("text") or "").strip():
                    steps.append(step("text", b["text"], since=epoch(row.get("timestamp"))))
                elif b.get("type") == "thinking" and str(b.get("thinking") or "").strip():
                    steps.append(step("think", b["thinking"]))
    else:
        whole = None                              # 紀錄讀完了：是檔案開頭還是讀到上限，呼叫的人才知道
    return bool(running), (steps[:mark] if whole else steps)[::-1], whole


def _codex_command(item):
    cmd = item.get("command")
    return str(cmd[-1] if isinstance(cmd, list) and cmd else cmd or "")


def _codex_item(p, row):
    item = p.get("item") or {}
    kind = item.get("type")
    state = "bad" if item.get("status") in ("failed", "declined") or item.get("exit_code") not in (None, 0) else "done"
    since = p["started_at_ms"] / 1000 if isinstance(p.get("started_at_ms"), (int, float)) else None
    if kind == "CommandExecution":
        return step("tool", _codex_command(item), "Shell", state, since)
    if kind == "McpToolCall":
        return step("tool", main_arg(item.get("arguments")), f"{item.get('server')}.{item.get('tool')}", state, since)
    if kind == "FileChange":
        return step("tool", tr("、").join(item.get("changes") or {}), "Edit", state, since)
    if kind == "ImageView":
        return step("tool", str(item.get("path") or "").removeprefix("file://"), "ViewImage", state, since)
    if kind == "ContextCompaction":
        return step("tool", "", "Compact", state, since)
    if kind == "AgentMessage":
        text = "\n".join(c.get("text", "") for c in item.get("content") or () if isinstance(c, dict))
        return step("text", text, since=epoch(row.get("timestamp"))) if text.strip() else None
    if kind == "Reasoning":
        text = " ".join(t for t in item.get("summary_text") or () if isinstance(t, str))
        return step("think", text.replace("**", "")) if text.strip() else None
    if kind == "UserMessage":
        return None
    query = item.get("query") or (item.get("action") or {}).get("query") or ""       # 網路搜尋這類擴充
    if not query and item.get("results"):
        query = next((r.get("title") or r.get("url") or "" for r in item["results"] if isinstance(r, dict)), "")
    return step("tool", str(query), str(item.get("kind") or kind or ""), state, since)


_ESCAPED = {"n": "\n", "t": "\t", "\n": ""}


def _codex_call(p, row):
    """還沒有結果的工具呼叫：exec 的內容是一段程式，裡面有 cmd 就只顯示那條指令。"""
    given = p.get("input") if p.get("type") == "custom_tool_call" else p.get("arguments")
    if p.get("name") == "exec":
        found = re.search(r"\bcmd\s*:\s*([`\"'])(.*?)(?<!\\)\1", given or "", re.S)
        raw = re.sub(r"\\(.)", lambda m: _ESCAPED.get(m.group(1), m.group(1)), found.group(2), flags=re.S) if found else given or ""
        return step("tool", raw, "Shell" if found else "exec", "run", epoch(row.get("timestamp")))
    try:
        given = json.loads(given)
    except (TypeError, ValueError):
        pass
    return step("tool", main_arg(given), str(p.get("name") or ""), "run", epoch(row.get("timestamp")))


def _codex_output(p):
    out = p.get("output")
    return out if isinstance(out, str) else " ".join(str(c.get("text") or "") for c in out or () if isinstance(c, dict))


CELL = re.compile(r"Script running with cell ID (\S+)")       # exec 先交回來、指令還在跑時，輸出的開頭
HANDLE = re.compile(r"""["']?(cell_id|session_id)["']?\s*:\s*["']?([\w:.-]+)""")


def _codex_origin(call, calls):
    """Codex 跑長指令時，幾秒後就先交回一個編號，之後用 wait（cell_id）或 write_stdin（session_id）等它。
    這時正在跑的是當初那條指令，不是「wait」：照編號找回交出它的那次呼叫。calls 由舊到新；找不到就用它自己。"""
    def gave(c, kind, handle):
        if kind == "cell_id":
            cell = CELL.search(c["out"])
            return bool(cell) and cell.group(1) == handle
        return bool(re.search(rf"(?<!\w){re.escape(handle)}(?!\w)", c["out"]))

    while call["step"]["name"] != "Shell":        # 每次都往更早的找，一定會停
        found = HANDLE.search(call["given"])
        before = found and next((c for c in calls[:calls.index(call)] if gave(c, *found.groups())), None)
        if not before:
            break
        call = before
    return call


def codex_turn(rows):
    """跟 claude_turn 一樣，讀 Codex 的 rollout：task_started 到現在。跑完的步驟看 item_completed，正在跑的看還沒有結果的呼叫。
    舊版 rollout 沒有 item_completed，就用工具呼叫和訊息本身。"""
    items, said, outputs, whole, ended = [], [], {}, None, False
    for row in rows:
        p = row.get("payload") or {}
        kind = p.get("type")
        if row.get("type") == "event_msg":
            if kind in ("task_complete", "turn_aborted"):
                return False, [], True
            if kind == "task_started":
                whole = True
                break
            if kind == "item_completed":
                items.append(_codex_item(p, row))
                ended = ended or not outputs and (p.get("item") or {}).get("type") == "CommandExecution"     # 最後一次交回之後，指令跑完了
        elif row.get("type") == "response_item":
            if kind in ("custom_tool_call_output", "function_call_output"):
                outputs[p.get("call_id")] = _codex_output(p)
            elif kind in ("custom_tool_call", "function_call"):
                got = _codex_call(p, row)
                answered = p.get("call_id") in outputs
                got["state"] = "done" if answered else "run"
                said.append({"step": got, "given": str(p.get("input") or p.get("arguments") or ""), "out": outputs.get(p.get("call_id"), ""), "answered": answered})
            elif kind == "message" and p.get("role") == "assistant":
                text = "\n".join(c.get("text", "") for c in p.get("content") or () if isinstance(c, dict))
                if text.strip():
                    said.append({"text": step("text", text, since=epoch(row.get("timestamp")))})
    calls = [c for c in said[::-1] if "step" in c]
    going = [c for c in calls if not c["answered"]]
    if not going and calls and CELL.search(calls[-1]["out"]) and not ended:
        going = calls[-1:]                        # 先交回來了，指令還在跑，Codex 正在想要不要等它
    live = []
    for call in going:
        call = _codex_origin(call, calls)
        call["step"]["state"] = "run"
        if call not in live:
            live.append(call)
    items = [i for i in items if i]
    past = items[::-1] if items else [c.get("step") or c["text"] for c in said[::-1] if c not in live]
    return True, past + [c["step"] for c in live], whole


WANTED = {"claude": (b'"type":"user"', b'"type":"assistant"', b'"turn_duration"', b'"type": "user"', b'"type": "assistant"'),
          "codex": (b'"event_msg"', b'"response_item"')}


def rows_of(path, kind):
    for line in lines_back(path):
        if not any(w in line for w in WANTED[kind]):
            continue
        try:
            row = json.loads(line)
        except ValueError:                        # 正在寫的半行、讀到上限切斷的
            continue
        if isinstance(row, dict):
            yield row


def record_of(session):
    """這個對話的紀錄檔：(路徑, claude 或 codex)；找不到回 None。"""
    from rooms import dispatch
    hit = _paths.get(session)
    if hit and time.time() - hit[0] < PATH_TTL:
        return hit[1]
    found = dispatch.claude_transcript_path(session)
    found = (found[0], "claude") if found else None
    if not found:
        path = dispatch.codex_rollout(session)
        found = (path, "codex") if path else None
    if found:
        _paths[session] = (time.time(), found)
    return found


IDLE = ("idle", "shell")          # Claude 閒著時寫的狀態；shell 是閒著、但有背景指令在跑
QUIET, HELD_TTL = 60, 60          # Codex 的紀錄檔這麼久沒動，才去看還有沒有程式開著它；看過的這麼久內不重看（秒）
_held = {}


def _codex_busy(path, session):
    """最近一個開始／結束記號是開始，就是正在跑。跑到一半整個程式沒了不會有結束記號：檔案安靜一陣子之後，
    沒有程式開著它就不算。"""
    for line in lines_back(path):
        if b'"task_started"' not in line and b'"task_complete"' not in line and b'"turn_aborted"' not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        kind = (row.get("payload") or {}).get("type") if row.get("type") == "event_msg" else ""
        if kind in ("task_complete", "turn_aborted"):
            return False
        if kind == "task_started":
            break
    if time.time() - os.path.getmtime(path) < QUIET:
        return True
    if time.time() - _held.get(session, (0,))[0] > HELD_TTL:
        from rooms import procs
        _held[session] = (time.time(), bool(procs.holding(session)))
    return _held[session][1]


def bare(command):
    """拿掉開頭的 cd：成員的指令多半先 cd 到很長的路徑，縮成一行時會看不到真正在跑什麼。"""
    return re.sub(r"^\s*(cd\s+(\"[^\"]*\"|'[^']*'|\S+?)\s*(&&|;|\n)\s*)+", "", command)


def same(command):
    """估時用：兩條指令算不算同一條。只去掉不影響跑多久的頭尾（先 cd、把輸出接去 tail），其他有一個字不同就不算：
    用真實紀錄量過，同一支程式換了參數，時間差兩倍以上的占多數，估了只會誤導。"""
    command = re.sub(r"\s*(2>&1)?\s*(\|\s*(tail|head)\b[^|;&\n]*)?$", "", bare(command))
    return " ".join(command.split())


def past_runs(rows, kind):
    """紀錄裡跑完的指令，由新到舊：(指令, 花了幾秒)。沒等到跑完就移到背景的不算。"""
    ends = {}
    for row in rows:
        if kind == "codex":
            p = row.get("payload") or {}
            item = p.get("item") or {}
            if p.get("type") == "item_completed" and item.get("type") == "CommandExecution" and p.get("started_at_ms") and p.get("completed_at_ms"):
                yield _codex_command(item), (p["completed_at_ms"] - p["started_at_ms"]) / 1000
            continue
        content = (row.get("message") or {}).get("content")
        for b in content if isinstance(content, list) else ():
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_result":
                more = row.get("toolUseResult")
                if not (isinstance(more, dict) and more.get("backgroundTaskId")):
                    ends[b.get("tool_use_id")] = epoch(row.get("timestamp"))
            elif b.get("type") == "tool_use" and b.get("id") in ends:
                start, end = epoch(row.get("timestamp")), ends.pop(b["id"])
                if b.get("name") == "Bash" and start and end:
                    yield str((b.get("input") or {}).get("command") or ""), end - start


def usual(session, command, since):
    """這條指令在同一個對話裡平常跑幾秒（最近幾次的中位數）；沒跑過回 None。同一次執行只翻一次紀錄。"""
    key = (since, command)
    if _usual.get(session, (None,))[0] != key:
        path, kind = record_of(session)
        want, took = same(command), []
        for was, seconds in past_runs(rows_of(path, kind), kind):
            if same(was) == want:
                took.append(seconds)
                if len(took) == USUAL_OF:
                    break
        _usual[session] = (key, round(statistics.median(took), 1) if want and took else None)
    return _usual[session][1]


def now_running(session):
    """正在跑的那個工具：{name, text, since, ran, usual}；沒有（在想、在寫）回 None。同時跑好幾個就給最早開始的。
    ran 是到此刻跑了幾秒：看的人可能在手機上，兩邊的時鐘不一定一樣，不能拿 since 自己減。"""
    steps = [s for s in doing(session)["steps"] if s["state"] == "run" and s.get("since")]
    if not steps:
        return None
    first = min(steps, key=lambda s: s["since"])
    whole, shell = first.get("full") or first["text"], first["name"] in ("Bash", "Shell")
    out = {"name": first["name"], "text": brief(bare(whole)) if shell else first["text"], "since": first["since"], "ran": round(max(0, time.time() - first["since"]), 1)}
    took = usual(session, whole, first["since"]) if shell else None
    return {**out, "usual": took} if took else out


def busy(session):
    """{running, now}：這個對話此刻是不是正在跑一輪（不管是誰叫醒的），手上跑的是什麼（沒有就不帶 now）。
    對話框每幾秒問一次，帶這一輪公開發言，點開才抓工具清單。
    紀錄檔看不出「被按掉」和「視窗關了」，所以 Claude 先看它自己寫的狀態，舊版沒寫才看紀錄檔。"""
    from rooms import dispatch, windows
    if not valid(session):
        raise ValueError(tr("沒有指定對話"))
    found = record_of(session)
    if not found:
        return {"running": False}
    if found[1] == "codex":
        running = _codex_busy(found[0], session)
    else:
        status = windows.claude_status(dispatch.claude_homes(), session)
        running = status is not None and (status not in IDLE if status else doing(session)["running"])
    out = {"running": running}
    if running:
        out["speech"] = doing(session).get("speech", [])
        now = now_running(session)
        if now:
            out["now"] = now
    return out


def valid(session):
    return bool(session and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:@+-]{0,199}", session))


def doing(session, have=""):
    """{running, steps, skipped, partial, rev}：這一輪的步驟（由舊到新，最近 SHOW 步）。沒有在跑就是空的，不拿上一輪的來充數。
    skipped：前面還有幾步沒給；partial：這一輪太長，更早的沒讀，連有幾步都不知道。
    rev 是這份紀錄的版本：畫面每 2 秒問一次、每一步又帶全文，上次拿到的 rev 用 have 帶回來，沒變就只回 {same}。"""
    if not valid(session):
        raise ValueError(tr("沒有指定對話"))
    found = record_of(session)
    if not found:
        return {"found": False, "running": False, "steps": [], "skipped": 0, "partial": False}
    path, kind = found
    info = os.stat(path)
    key = (path, info.st_size, info.st_mtime_ns)
    if have and have == f"{info.st_size:x}-{info.st_mtime_ns:x}":
        return {"same": True}
    if _cache.get(session, (None,))[0] == key:
        return _cache[session][1]
    running, steps, whole = (claude_turn if kind == "claude" else codex_turn)(rows_of(path, kind))
    out = {"found": True, "running": running, "steps": steps[-SHOW:], "skipped": max(0, len(steps) - SHOW),
           "partial": whole is None and info.st_size > READ_LIMIT, "rev": f"{info.st_size:x}-{info.st_mtime_ns:x}"}
    # 從同一次讀檔取文字，工具很多也不會把前幾段擠出 SHOW。壓縮重寫的同一段只留一份。
    speech, seen = [], set()
    for s in steps:
        if s["kind"] == "text":
            part = {"at": s.get("since"), "text": s.get("full") or s["text"]}
            identity = (part["at"], part["text"])
            if not part["at"] or identity not in seen:
                speech.append(part)
                seen.add(identity)
    out["speech"] = speech
    tools = [s for s in steps if s["kind"] == "tool"]
    out["tools"] = {"steps": tools[-SHOW:], "skipped": max(0, len(tools) - SHOW)}
    _cache[session] = (key, out)
    return out


def tools(session, have=""):
    """步驟框只傳工具操作。舊版小幫手混著傳時，畫面也只取工具。"""
    got = doing(session, have)
    if "tools" not in got:
        return got
    return {**{k: got[k] for k in ("found", "running", "partial", "rev")}, **got["tools"]}
