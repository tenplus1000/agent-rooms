"""成員這一輪正在做什麼：讀它自己的對話紀錄（Claude 的 transcript、Codex 的 rollout），整理成像 CLI 那樣一步一行的清單。

只讀。給私訊對話框的「正在回答」點開看用，由本機小幫手提供（紀錄檔在使用者的電腦上，容器裡的核心碰不到）。
紀錄檔可以到幾百 MB，每次都從檔尾往回讀，讀到這一輪的開頭就停；檔案沒變就用上次的結果。
"""
import json
import os
import re
import time

from rooms.i18n import tr

BLOCK = 256 * 1024
READ_LIMIT = 12 * 1024 * 1024     # 這一輪很長（或夾了大圖）時最多往回讀這麼多，更早的只說「前面還有」
CLIP = 200                        # 每一步最多幾個字
SHOW = 80                         # 最多給最近幾步
PATH_TTL = 30                     # 找紀錄檔要翻好幾個帳號的資料夾，找到後這幾秒內不重找

_paths, _cache = {}, {}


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
        return brief(given or "")
    for key in MAIN_ARG:
        if isinstance(given.get(key), str) and given[key].strip():
            return brief(given[key])
    rest = {k: v for k, v in given.items() if k != "session"}      # 房間工具都帶自己的 session，不用顯示
    return brief(rest) if rest else ""


def step(kind, text, name="", state="done"):
    """kind：tool／text／think；state：run 還在跑、done 跑完、bad 出錯（只有工具用）。"""
    return {"kind": kind, "name": name, "text": text, "state": state}


def claude_turn(rows):
    """rows：由新到舊的紀錄。回 (還在跑嗎, 步驟由舊到新, 有沒有讀到這一輪的開頭)。同一輪的 user 列有同一個 promptId。
    assistant 列沒有 promptId，往回讀到上一輪才知道越界了，所以記住這一輪最早的 user 列（mark），越過它多收的丟掉。"""
    steps, results, turn, running, whole, mark = [], {}, None, None, False, 0
    for row in rows:
        kind = row.get("type")
        if row.get("isSidechain"):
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
            if turn and prompt and prompt != turn:
                whole = True
                break
            turn, mark = turn or prompt, len(steps)
            for b in answers:
                results[b.get("tool_use_id")] = "bad" if b.get("is_error") else "done"
            if asked and not prompt:              # 舊版紀錄沒有 promptId：使用者講的那一句就是開頭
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
                    steps.append(step("tool", main_arg(b.get("input")), str(b.get("name") or ""), results.get(b.get("id"), "run")))
                elif b.get("type") == "text" and str(b.get("text") or "").strip():
                    steps.append(step("text", brief(b["text"])))
                elif b.get("type") == "thinking" and str(b.get("thinking") or "").strip():
                    steps.append(step("think", brief(b["thinking"])))
    else:
        whole = None                              # 紀錄讀完了：是檔案開頭還是讀到上限，呼叫的人才知道
    return bool(running), (steps[:mark] if whole else steps)[::-1], whole


def _codex_item(item):
    kind = item.get("type")
    state = "bad" if item.get("status") in ("failed", "declined") or item.get("exit_code") not in (None, 0) else "done"
    if kind == "CommandExecution":
        cmd = item.get("command")
        cmd = cmd[-1] if isinstance(cmd, list) and cmd else cmd or ""
        return step("tool", brief(cmd), "Shell", state)
    if kind == "McpToolCall":
        return step("tool", main_arg(item.get("arguments")), f"{item.get('server')}.{item.get('tool')}", state)
    if kind == "FileChange":
        return step("tool", brief(tr("、").join(item.get("changes") or {})), "Edit", state)
    if kind == "ImageView":
        return step("tool", brief(str(item.get("path") or "").removeprefix("file://")), "ViewImage", state)
    if kind == "ContextCompaction":
        return step("tool", "", "Compact", state)
    if kind == "AgentMessage":
        text = " ".join(c.get("text", "") for c in item.get("content") or () if isinstance(c, dict))
        return step("text", brief(text)) if text.strip() else None
    if kind == "Reasoning":
        text = " ".join(t for t in item.get("summary_text") or () if isinstance(t, str))
        return step("think", brief(text.replace("**", ""))) if text.strip() else None
    if kind == "UserMessage":
        return None
    query = item.get("query") or (item.get("action") or {}).get("query") or ""       # 網路搜尋這類擴充
    if not query and item.get("results"):
        query = next((r.get("title") or r.get("url") or "" for r in item["results"] if isinstance(r, dict)), "")
    return step("tool", brief(query), str(item.get("kind") or kind or ""), state)


def _codex_call(p):
    """還沒有結果的工具呼叫：exec 的內容是一段程式，裡面有 cmd 就只顯示那條指令。"""
    given = p.get("input") if p.get("type") == "custom_tool_call" else p.get("arguments")
    if p.get("name") == "exec":
        found = re.search(r"\bcmd\s*:\s*([`\"'])(.*?)(?<!\\)\1", given or "", re.S)
        return step("tool", brief(found.group(2) if found else given or ""), "Shell" if found else "exec", "run")
    try:
        given = json.loads(given)
    except (TypeError, ValueError):
        pass
    return step("tool", main_arg(given), str(p.get("name") or ""), "run")


def codex_turn(rows):
    """跟 claude_turn 一樣，讀 Codex 的 rollout：task_started 到現在。跑完的步驟看 item_completed，正在跑的看還沒有結果的呼叫。
    舊版 rollout 沒有 item_completed，就用工具呼叫和訊息本身。"""
    items, calls, answered, whole = [], [], set(), None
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
                items.append(_codex_item(p.get("item") or {}))
        elif row.get("type") == "response_item":
            if kind in ("custom_tool_call_output", "function_call_output"):
                answered.add(p.get("call_id"))
            elif kind in ("custom_tool_call", "function_call"):
                got = _codex_call(p)
                got["state"] = "done" if p.get("call_id") in answered else "run"
                calls.append(got)
            elif kind == "message" and p.get("role") == "assistant":
                text = " ".join(c.get("text", "") for c in p.get("content") or () if isinstance(c, dict))
                if text.strip():
                    calls.append(step("text", brief(text)))
    items = [i for i in items if i]
    if items:
        steps = [c for c in calls if c["state"] == "run" and c["kind"] == "tool"] + items
    else:
        steps = calls
    return True, steps[::-1], whole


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


def busy(session):
    """{running}：這個對話此刻是不是正在跑一輪，不管是誰叫醒的。私訊框每幾秒問一次，所以只回這一項，步驟點開才讀（doing）。
    紀錄檔看不出「被按掉」和「視窗關了」，所以 Claude 先看它自己寫的狀態，舊版沒寫才看紀錄檔。"""
    from rooms import dispatch, windows
    if not valid(session):
        raise ValueError(tr("沒有指定對話"))
    found = record_of(session)
    if not found:
        return {"running": False}
    if found[1] == "codex":
        return {"running": _codex_busy(found[0], session)}
    status = windows.claude_status(dispatch.claude_homes(), session)
    return {"running": status is not None and (status not in IDLE if status else doing(session)["running"])}


def valid(session):
    return bool(session and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:@+-]{0,199}", session))


def doing(session):
    """{running, steps, skipped, partial}：這一輪的步驟（由舊到新，最近 SHOW 步）。沒有在跑就是空的，不拿上一輪的來充數。
    skipped：前面還有幾步沒給；partial：這一輪太長，更早的沒讀，連有幾步都不知道。"""
    if not valid(session):
        raise ValueError(tr("沒有指定對話"))
    found = record_of(session)
    if not found:
        return {"found": False, "running": False, "steps": [], "skipped": 0, "partial": False}
    path, kind = found
    info = os.stat(path)
    key = (path, info.st_size, info.st_mtime_ns)
    if _cache.get(session, (None,))[0] == key:
        return _cache[session][1]
    running, steps, whole = (claude_turn if kind == "claude" else codex_turn)(rows_of(path, kind))
    out = {"found": True, "running": running, "steps": steps[-SHOW:], "skipped": max(0, len(steps) - SHOW),
           "partial": whole is None and info.st_size > READ_LIMIT}
    _cache[session] = (key, out)
    return out
