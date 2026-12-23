"""查原話的第二站：history-search（HS），使用者另外裝的對話紀錄搜尋工具（https://github.com/tenplus1000/history-search）。

核心只有房間紀錄和 hook 記下的對話；更早的、別的程式裡的對話在 HS 的資料庫。核心常跑在容器裡碰不到它，
所以這一步由主機這邊的 room 指令和 MCP 工具來做。沒裝 HS 的電腦直接跳過，只用核心的結果。

找它的位置：ROOMS_HISTORY_SEARCH（可寫在 local.env），沒設就是家目錄的 history-search。用它自己的 Python 另開一個程序查：
它的相依套件不必裝進房間工具，查太久也停得掉。同一個檔兩種用法：匯入時是 lookup()，當程式跑時（_main）是查的那一端。

HS 裡標成 user 的不全是使用者打的：別人轉述的話送進成員對話，也會記在 user 那一欄。把它當成使用者的原話，
假的轉述傳過一次就會變成「查到」。所以每一筆都回原始紀錄確認是人打的（_by_person），認不出來源的摘要、筆記不算。
"""

import datetime
import json
import os
import re
import subprocess
import sys

SECONDS = 20                # 一句最多查這麼久
WINDOW = 600                # 有給時間：前後這麼多秒內（跟核心的 QUOTE_WINDOW 一樣）
PAGE, NEWEST, OLDEST = 30, 5, 3       # 一頁幾筆；從新的翻幾頁、再從舊的翻幾頁（轉述都在原話之後，原話常是最早那筆）
# 程式放進 user 那一欄的，各家的開頭（舊紀錄沒有標來源的欄位，只能看這個）
PROGRAM_HEADS = ("<task-notification>", "<system-reminder>", "<local-command-", "<command-", "<bash-", "<turn_aborted>",
                 "<environment_context>", "<INSTRUCTIONS>", "<codex_internal_context", "<recommended_plugins>",
                 "# AGENTS.md instructions", "This session is being continued from a previous conversation",
                 "Another Claude session", "Stop hook feedback:", "[SYSTEM NOTIFICATION", "[Cross-session delivery",
                 "The following is the Codex agent history")


class Unavailable(Exception):
    """這台沒有 HS，或它這次沒答出來。原因給人看；reason 空的就是沒裝。"""


def folder():
    """HS 的資料夾；沒裝（或還沒匯入過）回空字串。"""
    root = os.path.expanduser(os.environ.get("ROOMS_HISTORY_SEARCH", "").strip() or os.path.join("~", "history-search"))
    ready = all(os.path.isfile(os.path.join(root, *p)) for p in (("store.py",), ("data", "history.sqlite3")))
    return root if ready else ""


def lookup(quote, at="", session="", seconds=SECONDS):
    """這句使用者有沒有說過：回 {"provider", "title", "at", "origin", "url", "text"}，沒有回 None。
    at、session 有給就只在那段時間、那個對話裡找。查不了丟 Unavailable。"""
    from rooms.identity import relay_marks
    root = folder()
    if not root:
        raise Unavailable("")
    python = os.path.join(root, ".venv", "bin", "python")
    heads, anywhere = relay_marks()
    job = {"folder": root, "quote": quote, "at": at, "session": session, "heads": heads, "anywhere": anywhere}
    try:
        done = subprocess.run([python if os.path.isfile(python) else sys.executable, "-I", "-X", "utf8", os.path.abspath(__file__)],
                              input=json.dumps(job), capture_output=True, text=True, encoding="utf-8", timeout=seconds)
        if done.returncode:
            raise Unavailable((done.stderr.strip().splitlines() or ["?"])[-1])
        return json.loads(done.stdout)
    except subprocess.TimeoutExpired:
        raise Unavailable(f"> {seconds}s") from None
    except (OSError, ValueError) as error:
        raise Unavailable(str(error)) from None


# ── 以下在 HS 的 Python 裡跑，只用標準函式庫和它的 store ──────────────

def _squash(text):
    return "".join(str(text or "").split())


def _queries(quote):
    """HS 照字面搜尋，空白也算字，三個字以上才有索引（更短的要掃整個資料庫）。依序試：空白處斷開的幾段都要有；
    整句照寫；整句去掉空白；前半；後半（原文在句子中間多了空白或換行時，前面幾種會落空）。
    這裡只決定撈哪些出來，查到的都還要整句比對。"""
    text = " ".join(str(quote).replace('"', " ").split())
    flat = text.replace(" ", "")
    half = max(3, len(flat) // 2)
    pieces = sorted((p for p in text.split() if len(p) >= 3), key=len, reverse=True)[:4]
    asked = [" ".join(f'"{p[:100]}"' for p in pieces)] if pieces else []
    asked += [f'"{p}"' for p in (text[:200].strip(), flat[:200], flat[:half][-100:], flat[-half:][:100]) if len(p) >= 3]
    return list(dict.fromkeys(asked))


def _row(origin):
    """原始紀錄的那一行；不是一行一筆的格式、檔案不在了就回 None。"""
    path, locator = origin["path"], origin["locator"]
    if not locator.startswith("line:") or not os.path.isfile(path):
        return None
    want = int(locator[5:])
    if path.endswith(".zst"):
        import zstandard
        source = zstandard.open(path, "rt", encoding="utf-8")
    else:
        source = open(path, "rb")                 # 對話檔可以有幾百 MB：不解碼，只數行
    with source as fh:
        first = line = fh.readline()
        for _ in range(want - 1):
            line = fh.readline()
    try:
        return json.loads(first), json.loads(line)
    except ValueError:
        return None


def _by_person(origin, provider):
    """這筆紀錄是不是人打的：(是不是, 原文；沒有另外的原文就是 None)。"""
    path = origin["path"]
    if path.endswith(".md") or "subagents" in re.split(r"[\\/]", path):
        return False, None                       # 摘要、筆記、鏡像不是原始紀錄；子代理的「使用者」是派它的 agent
    rows = _row(origin)
    if not rows:
        return True, None                        # 沒有原始那一行可看（例如匯出的 ChatGPT 對話）：靠開頭判
    first, row = rows
    if provider == "claude":
        source = row.get("origin")
        return (row.get("type") == "user" and not any(row.get(k) for k in ("isMeta", "isSidechain", "isCompactSummary"))
                and not str(row.get("entrypoint") or "").startswith("sdk")          # claude -p：程式開的
                and (not isinstance(source, dict) or source.get("kind") == "human")), None
    if provider == "codex":
        source = (first.get("payload") or {}).get("source") if first.get("type") == "session_meta" else None
        return not isinstance(source, dict) and source != "exec", None              # 子代理、codex exec：程式開的
    if provider == "rooms":
        return not row.get("notebook"), row.get("text")                             # 記事本是草稿，不是對誰說的話
    return True, None


def _find(store, job):
    want = _squash(job["quote"])
    heads = tuple(job["heads"]) + PROGRAM_HEADS
    span = {}
    if job["at"]:
        moment = datetime.datetime.fromisoformat(job["at"].strip().replace(" ", "T")).astimezone(datetime.timezone.utc)
        span = {k: (moment + datetime.timedelta(seconds=s)).isoformat() for k, s in (("after", -WINDOW), ("before", WINDOW + 1))}
    seen = set()
    for query in _queries(job["quote"]):
        for sort, pages in (("newest", NEWEST), ("oldest", OLDEST)):
            offset = 0
            for _ in range(pages):
                got = store.search(query, role="user", limit=PAGE, offset=offset, sort=sort, **span)
                for hit in got["results"]:
                    if hit["message_id"] in seen:
                        continue
                    seen.add(hit["message_id"])
                    found = _check(store, hit, want, heads, job)
                    if found:
                        return found
                offset = got["next_offset"]
                if offset is None:
                    break
            if offset is None:
                break                            # 從新的那邊就翻完了，不用再從舊的翻一次
    return None


def _check(store, hit, want, heads, job):
    body, start = "", 0
    while start is not None:
        part = store.read_message(hit["message_id"], start, 30000)
        body, start = body + part["text"], part["next_start"]
    if want not in _squash(body) or body.lstrip().startswith(heads):
        return None                              # 先看開頭：多半是轉述，不用回去翻原始紀錄
    for origin in hit["origins"]:
        if job["session"] and job["session"] not in origin["path"] + " " + (hit["url"] or ""):
            continue
        person, text = _by_person(origin, hit["provider"])
        text = body if text is None else text
        if not person or want not in _squash(text) or text.lstrip().startswith(heads) or any(m in text for m in job["anywhere"]):
            continue
        return {"provider": hit["provider"], "title": hit["title"][:80], "at": hit["timestamp"], "url": hit["url"] or "",
                "origin": f"{origin['path']}:{origin['locator'].removeprefix('line:')}", "text": text[:4000]}
    return None


def _main():
    job = json.load(sys.stdin)
    sys.path.insert(0, job["folder"])
    import store
    print(json.dumps(_find(store, job), ensure_ascii=False))


if __name__ == "__main__":
    _main()
