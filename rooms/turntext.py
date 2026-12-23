"""這一輪裡成員寫給使用者看的每一段文字（私訊貼回用，設計理由在規格「成員對話」）。

三個來源：Claude 視窗的對話紀錄（transcript）、背景 Claude 的 stream-json 輸出、Codex 的 rollout。
都回 [{"at": 什麼時候寫的（epoch 秒，沒有就是 None）, "text": 原文}]，舊的在前；工具呼叫、工具結果、思考、
子代理的話、Claude Code 自己填的錯誤訊息（<synthetic>）不算。讀不到就回空的，由呼叫的人退回最後一段。
"""
import datetime
import json
import os

from rooms.doing import lines_back
from rooms.i18n import tr

READ_LIMIT = 64 * 1024 * 1024     # 一輪裡夾了很多大圖時最多往回讀這麼多
OTHER_TURNS = 3                   # 往回找這一輪時最多翻過幾個別的輪：那一輪沒寫進紀錄檔時不要把整份讀完


def epoch(stamp):
    try:
        return datetime.datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def squash(text):
    return "".join(str(text or "").split())


def has_last(parts, last):
    """最後一段是不是已經在裡面了（只比最後一段：同一句話前面可能也講過）。"""
    return bool(parts) and squash(parts[-1]["text"]) == squash(last)


def with_last(parts, last, at=None):
    """紀錄檔還沒寫進最後一段時補上；一段都沒讀到就只有最後一段。"""
    return parts if not squash(last) or has_last(parts, last) else parts + [{"at": at, "text": last.strip()}]


def _rows(path, words):
    for line in lines_back(path, READ_LIMIT):
        if not any(w in line for w in words):
            continue
        try:
            row = json.loads(line)
        except ValueError:                        # 正在寫的半行、讀到上限切斷的
            continue
        if isinstance(row, dict):
            yield row


def _claude_texts(row):
    """Claude 的一列（紀錄檔和 stream-json 同一種寫法）裡給使用者看的文字。"""
    msg = row.get("message") or {}
    if row.get("type") != "assistant" or row.get("isSidechain") or row.get("parent_tool_use_id") \
            or msg.get("model") == "<synthetic>" or not isinstance(msg.get("content"), list):
        return []
    at = epoch(row.get("timestamp"))
    return [{"at": at, "text": b["text"].strip()} for b in msg["content"]
            if isinstance(b, dict) and b.get("type") == "text" and str(b.get("text") or "").strip()]


def _cut(parts):
    """讀到上限還沒到這一輪的開頭：前面少了幾段要講出來，不能讓人以為就這些。"""
    return [{"at": parts[0]["at"], "text": tr("（這一輪太長，更早的文字沒有讀到，在它自己的對話裡看得到）")}] + parts if parts else []


def _whole_file(path):
    return os.path.getsize(path) <= READ_LIMIT


def claude_turns(path):
    """Claude 的對話紀錄切成一輪一輪，新的在前：{"ids": 這一輪出現過的 prompt_id, "at": 開頭的時間（epoch 秒）,
    "ended": 有沒有好好結束（被中斷的沒有 turn_duration）, "parts": 寫給使用者看的文字，舊的在前}。

    一輪的開頭是帶 turnPromptId 的 user 列，上一輪的結尾是 turn_duration。不能看到 promptId 變了就當成換一輪：
    做到一半插進來的話也會換 promptId，照它切會漏掉前半段。壓縮上下文補的那份摘要也帶 turnPromptId，它不是開頭：
    做到一半壓縮時，前後是同一輪。"""
    def turn(at=None):
        return {"ids": ids, "at": at, "ended": ended, "parts": parts[::-1]}
    parts, ids, ended = [], set(), False          # parts 由新到舊
    for row in _rows(path, (b'"user"', b'"assistant"', b'"turn_duration"')):
        if row.get("isSidechain"):
            continue
        if row.get("type") == "user":
            ids.add(row.get("promptId"))
            if row.get("turnPromptId") and not row.get("isCompactSummary"):
                yield turn(epoch(row.get("timestamp")))
                parts, ids, ended = [], set(), False
        elif row.get("type") == "assistant":
            parts += [p for p in reversed(_claude_texts(row)) if p not in parts]     # 壓縮後會把留下的幾列再寫一次
        elif row.get("subtype") == "turn_duration":
            if ids or parts:                      # 上一輪的結尾；這一輪的開頭沒記到（舊版沒有 turnPromptId）
                yield turn()
                parts, ids = [], set()
            ended = True
    if ids or parts:
        yield dict(turn(), parts=parts[::-1] if _whole_file(path) else _cut(parts[::-1]))


def claude_transcript(path, prompt=""):
    """Claude 的對話紀錄裡 prompt（Stop hook 給的 prompt_id）那一輪的文字；沒給 prompt 就是最近一輪。"""
    try:
        for n, turn in enumerate(claude_turns(path)):
            if (prompt in turn["ids"]) if prompt else turn["parts"]:
                return turn["parts"]
            if n >= OTHER_TURNS:
                break
    except OSError:
        pass
    return []


def claude_stream(stdout):
    """背景 Claude 那一輪（claude -p --output-format stream-json）的文字。"""
    parts = []
    for line in (stdout or "").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            parts += _claude_texts(row)
    return parts


def codex_rollout(path, turn):
    """Codex 的 rollout 裡 turn 那一輪的文字：item_completed 的 AgentMessage；舊版沒有這種事件，就用 assistant 的 message。"""
    items, messages, inside = [], [], False       # 由新到舊
    try:
        for row in _rows(path, (b'"AgentMessage"', b'"assistant"', b'"task_started"', b'"task_complete"', b'"turn_aborted"')):
            p = row.get("payload")
            if not isinstance(p, dict):
                continue
            kind = p.get("type")
            if row.get("type") == "event_msg" and kind in ("task_complete", "turn_aborted"):
                if inside:                        # 上一輪的結尾（這一輪的開頭沒記到）
                    break
                inside = (p.get("turn_id") or "") == turn
            elif not inside:
                continue
            elif row.get("type") == "event_msg" and kind == "task_started":
                break
            else:
                item = p.get("item") if kind == "item_completed" else None
                if isinstance(item, dict) and item.get("type") == "AgentMessage":
                    where, content = items, item.get("content")
                elif row.get("type") == "response_item" and kind == "message" and p.get("role") == "assistant":
                    where, content = messages, p.get("content")
                else:
                    continue
                text = "\n".join(str(c.get("text") or "") for c in content or () if isinstance(c, dict)).strip()
                if text:
                    where.append({"at": epoch(row.get("timestamp")), "text": text})
        else:
            if inside and not _whole_file(path):
                return _cut((items or messages)[::-1])
    except OSError:
        return []
    return (items or messages)[::-1]
