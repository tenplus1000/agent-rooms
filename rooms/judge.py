"""判官：成員在房裡講話時，問決策模型（預設 Jev）除了被 @ 的人，還有誰該被叫醒。

每個沒被 @ 的成員問兩題、取高的：在對他說話／要他讀到或去做什麼嗎（QUESTION），
會不會改變他正在做的工作（IMPACT）。state 帶最近幾則對話，看得出是誰派的工作。
題目用真實的房間訊息加只改一處的配對句驗過（中文、全部成員一發問完、門檻 0.5）。
每一發（含失敗）都寫進 <data>/judge.jsonl：題目與答案是之後換模型（例如自架的服務）時拿來比的資料。

環境變數：
  ROOMS_JUDGE=off        關掉判官（沒 @ 的訊息退回叫負責人）
  ROOMS_JUDGE_URL        端點，預設 OpenRouter 的 decisions
  ROOMS_JUDGE_MODEL      模型，預設 typesafe/jev-1.14
  ROOMS_JUDGE_KEY_FILE   金鑰檔，每一發重讀，換檔不用重啟；優先於下面兩個
  ROOMS_JUDGE_KEY        金鑰；沒設就用 OPENROUTER_API_KEY
  ROOMS_JUDGE_TIMEOUT    秒數，預設 8
"""

import datetime
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

from rooms.identity import USER_NAME

URL = "https://openrouter.ai/api/alpha/decisions"
# 打 OpenRouter 時只走不收資料、零保留的供應商。
# 沒有這種路線的模型會回 404「No endpoints found matching your data policy」，照一般判官錯誤處理。
NO_RETENTION = {"data_collection": "deny", "zdr": True}
MODEL = "typesafe/jev-1.14"
THRESHOLD = 0.5
QUESTION = "這則訊息是在對「{x}」說話，或需要「{x}」讀到、回應或去做什麼嗎？只問{x}本人，房裡其他成員不算。"
IMPACT = "這則訊息說的事，會不會改變「{x}」正在做的工作（例如要停下、要接手、要配合，或會碰到他的檔案、程序）？只問{x}本人。"


def enabled():
    if os.environ.get("ROOMS_JUDGE", "").strip().lower() == "off":
        return False
    return bool(_key()) or "openrouter.ai" not in _url()


def _url():
    return os.environ.get("ROOMS_JUDGE_URL", "").strip() or URL


def request_body(model, state, questions):
    body = {"model": model, "state": state, "questions": questions}
    if "openrouter.ai" in _url():
        body["provider"] = NO_RETENTION
    return json.dumps(body).encode("utf-8")


def _key():
    path = os.environ.get("ROOMS_JUDGE_KEY_FILE", "").strip()
    if path:
        try:
            with open(path, encoding="utf-8") as fh:
                got = fh.read().strip()
            if got:
                return got
        except OSError:
            pass
    return os.environ.get("ROOMS_JUDGE_KEY", "").strip() or os.environ.get("OPENROUTER_API_KEY", "").strip()


# OpenRouter 不收這把 key 時叫誰：核心啟動時設成 (HTTP 代碼, key) 的函式（見 server.serve）；沒設就只留在 judge.jsonl。
on_key_refused = None


def _key_refused(exc):
    """401 不認得或到期、402 沒錢或額度用完。OpenRouter 的文件對「key 自己的上限用完」寫了 402 和 403 兩種，
    403 也用在內容審查，所以只有內文說是額度上限的才算。"""
    if exc.code in (401, 402):
        return True
    if exc.code != 403:
        return False
    try:
        error = json.loads(exc.read().decode("utf-8"))["error"]
        return bool((error.get("metadata") or {}).get("limit_source")) or "limit exceeded" in str(error.get("message")).lower()
    except Exception:
        return False


def _open(req, timeout):
    """每一種判官問題都從這裡送出。key 被退就通知，錯誤照樣往外丟，呼叫端的退回行為不變。"""
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        key = (req.get_header("Authorization") or "").removeprefix("Bearer ")     # 真的送出去的那把，不重讀檔案
        if key and on_key_refused and _key_refused(exc):
            threading.Thread(target=on_key_refused, args=(exc.code, key), name="judge_key_refused", daemon=True).start()     # 不拖慢判官
        raise


def state_of(room_name, roles, speaker, text, mentioned=(), context=()):
    """roles：[(名字, 在做什麼)]，說話的人也列在裡面（模型要知道誰是誰）。
    context：[(誰, 說了什麼)]，這則之前最近的幾則；mentioned：這則 @ 了誰。"""
    lines = [f"房間「{room_name}」的成員（{USER_NAME} 不在房裡，透過負責人看房間）："]
    lines += [f"- {name}：{role}" for name, role in roles]
    if context:
        lines += ["", "最近的對話："] + [f"- {who}：「{said}」" for who, said in context]
    tag = f"（訊息裡 @ 了：{'、'.join(mentioned)}）" if mentioned else "（沒有用 @ 點名任何房裡的成員）"
    lines += ["", f"剛剛「{speaker}」在房裡說了這則訊息{tag}：", f"「{text}」"]
    return "\n".join(lines)


def addressees(log_path, room_name, roles, speaker, text, targets, mentioned=(), context=(), room_id=None, call=None):
    """回 ({名字: 機率}, None)；判官叫不到回 (None, 錯誤)。targets 是要問的成員名字（說話者、被 @ 的除外）。

    call 是這一發的編號：同一個編號也寫進那則發言的 judged，紀錄和房間事件靠它對上（房名會改、同一人會連發）。"""
    state = state_of(room_name, roles, speaker, text, mentioned, context)
    questions = {}
    for i, x in enumerate(targets):
        questions[f"q{i}"] = {"type": "noul", "instructions": QUESTION.format(x=x)}
        questions[f"i{i}"] = {"type": "noul", "instructions": IMPACT.format(x=x)}
    model = os.environ.get("ROOMS_JUDGE_MODEL", "").strip() or MODEL
    row = {"at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
           "call": call, "room_id": room_id, "room": room_name, "speaker": speaker, "requested_model": model, "state": state, "questions": questions}
    started = time.time()
    probs, error = None, None
    try:
        headers = {"Content-Type": "application/json"}
        if _key() and "openrouter.ai" in _url():
            headers["Authorization"] = f"Bearer {_key()}"
        body = request_body(model, state, questions)
        req = urllib.request.Request(_url(), data=body, method="POST", headers=headers)
        with _open(req, timeout=float(os.environ.get("ROOMS_JUDGE_TIMEOUT", "8"))) as resp:
            got = json.loads(resp.read().decode("utf-8"))
        answers = got["answers"]
        probs = {x: max(float(answers[f"q{i}"]["noul"]), float(answers[f"i{i}"]["noul"]))
                 for i, x in enumerate(targets)}
        row.update(model=got.get("model"), answers=answers, cost=(got.get("usage") or {}).get("cost"))
    except Exception as exc:          # 不重試；退回由呼叫的一方處理
        error = f"{type(exc).__name__}: {exc}"
        row["error"] = error
    row["elapsed"] = round(time.time() - started, 2)
    try:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return probs, error


# 權利合規提醒：使用者不要成員把授權、版權、取樣條款、同意範圍、補助規定這類疑慮寫進房間；作業事實照寫。
# 配對驗證：原本 38 則＋補助事實／加警告 18 則＋12-17 誤擋的 8 則真實訊息，
# 全部翻對：該擋最低 0.78、該放最高 0.49。真實訊息重掃：12-13～12-17 的 500 則沒有誤擋；
# 11-08 的 500 則擋下 7 則，都是權利提醒或要使用者確認權利的待辦。
RIGHTS = "這則訊息是不是在作業事實之外，另外加上法律上的權利或補助規定方面的疑慮、警告或保留：例如著作權、作品的使用授權、取樣素材（Splice 等）條款、同意書或同意範圍、肖像或個資、重複補助、自籌和其他經費來源要怎麼列明、揭露義務；或要求先查證這類權利、先確認能不能用、先簽同意；或留下要使用者確認權利、署名怎麼標的待辦或佔位（【待確認】這類）？（這些不算：照實寫出補助或合約規定的內容——天數、金額、比例、期限、違約金、罰則或解約條件、要交哪些文件、誰簽名；回報查到、查不到哪些條文；規定怎麼執行還不確定（例如天數怎麼算、幾點能進場、哪些支出項目能報）、列出要去問的問題；轉述使用者已經做的決定或指示、照著做。電腦權限、登入、OAuth、API key、工具要不要核准、檔案讀寫權限，也不算）"
RIGHTS_THRESHOLD = 0.6


# 送到雲端成員的訊息是不是在等它回話（沒回才提醒找它的人）。12-19 配對驗證 12 組全對：
# 問句／要回報／要確認有沒有標錯 ≥ 0.92；通知、確認好了、道謝、換主持通知 ≤ 0.20。
REPLY = ("這則訊息是不是在等「{x}」回話：問它問題、要它回報結果、要它確認或做完說一聲？"
         "只是通知它、告訴它結果或確認事情好了、道謝、轉告、不需要它開口的，不算。")


def expects_reply(log_path, speaker, text, x):
    """回 (機率, None)；叫不到回 (None, 錯誤)。每一發都記進 judge.jsonl。"""
    state = f"剛剛「{speaker}」在工作房間裡對 AI 成員「{x}」發了這則訊息：\n「{text}」"
    questions = {"reply": {"type": "noul", "instructions": REPLY.format(x=x)}}
    model = os.environ.get("ROOMS_JUDGE_MODEL", "").strip() or MODEL
    row = {"at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), "kind": "expects_reply",
           "requested_model": model, "state": state, "questions": questions}
    started = time.time()
    prob, error = None, None
    try:
        headers = {"Content-Type": "application/json"}
        if _key() and "openrouter.ai" in _url():
            headers["Authorization"] = f"Bearer {_key()}"
        req = urllib.request.Request(_url(), data=request_body(model, state, questions), method="POST", headers=headers)
        with _open(req, timeout=float(os.environ.get("ROOMS_JUDGE_TIMEOUT", "8"))) as resp:
            got = json.loads(resp.read().decode("utf-8"))
        prob = float(got["answers"]["reply"]["noul"])
        row.update(model=got.get("model"), answers=got["answers"], cost=(got.get("usage") or {}).get("cost"))
    except Exception as exc:          # 叫不到：呼叫的一方照舊提醒
        error = f"{type(exc).__name__}: {exc}"
        row["error"] = error
    row["elapsed"] = round(time.time() - started, 2)
    try:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return prob, error


def rights(log_path, speaker, text):
    """回 (機率, None)；叫不到回 (None, 錯誤)。每一發都記進 judge.jsonl。"""
    state = f"剛剛「{speaker}」在工作房間裡發了這則訊息，要給其他 AI 成員或使用者看：\n「{text}」"
    questions = {"warn": {"type": "noul", "instructions": RIGHTS}}
    model = os.environ.get("ROOMS_JUDGE_MODEL", "").strip() or MODEL
    row = {"at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), "kind": "rights",
           "requested_model": model, "state": state, "questions": questions}
    started = time.time()
    prob, error = None, None
    try:
        headers = {"Content-Type": "application/json"}
        if _key() and "openrouter.ai" in _url():
            headers["Authorization"] = f"Bearer {_key()}"
        body = request_body(model, state, questions)
        req = urllib.request.Request(_url(), data=body, method="POST", headers=headers)
        with _open(req, timeout=float(os.environ.get("ROOMS_JUDGE_TIMEOUT", "8"))) as resp:
            got = json.loads(resp.read().decode("utf-8"))
        prob = float(got["answers"]["warn"]["noul"])
        row.update(model=got.get("model"), answers=got["answers"], cost=(got.get("usage") or {}).get("cost"))
    except Exception as exc:          # 叫不到就放行：不能因為判官掛了卡住大家的工作
        error = f"{type(exc).__name__}: {exc}"
        row["error"] = error
    row["elapsed"] = round(time.time() - started, 2)
    try:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return prob, error


# 下線的對話該不該收起來：兩題配對驗過（交件／額度用完、報告寫好／做到一半、目標達成／進行中、
# 測試完／常駐、做完沒後續／問要不要接著做），都在那一處翻面。做完 ≥ 門檻且還有沒做完的 < 門檻才建議收。
DONE = "這個對話手上的工作已經做完、交出去，或明確不用再做了嗎？"
PENDING = "這個對話還有做到一半、或答應了還沒做的事，之後要叫它回來接著做嗎？"


def shelve_hint(log_path, state):
    """回 ({"done": 機率, "pending": 機率}, None)；叫不到回 (None, 錯誤)。每一發都記進 judge.jsonl。"""
    questions = {"done": {"type": "noul", "instructions": DONE}, "pending": {"type": "noul", "instructions": PENDING}}
    model = os.environ.get("ROOMS_JUDGE_MODEL", "").strip() or MODEL
    row = {"at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), "kind": "shelve",
           "requested_model": model, "state": state, "questions": questions}
    started = time.time()
    probs, error = None, None
    try:
        headers = {"Content-Type": "application/json"}
        if _key() and "openrouter.ai" in _url():
            headers["Authorization"] = f"Bearer {_key()}"
        body = request_body(model, state, questions)
        req = urllib.request.Request(_url(), data=body, method="POST", headers=headers)
        with _open(req, timeout=float(os.environ.get("ROOMS_JUDGE_TIMEOUT", "8"))) as resp:
            got = json.loads(resp.read().decode("utf-8"))
        probs = {k: float(got["answers"][k]["noul"]) for k in questions}
        row.update(model=got.get("model"), answers=got["answers"], cost=(got.get("usage") or {}).get("cost"))
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        row["error"] = error
    row["elapsed"] = round(time.time() - started, 2)
    try:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return probs, error


# 成員上下文快滿時該不該提醒換人（2026-12-27）。兩題判錯的方向相反，所以兩題都說「一筆一筆」才提醒：
# SAME 會把要記得過程的單項任務也當成連續；LINE 會把一版一版改同一支片當成一次性任務。
# 題目不放任何例子（放了例子就等於把答案寫進題目）；判官看的是成員最近的往來，不是工作說明。
# 驗法：27 個房裡的真實成員（13 個長期／一版版改、14 個標資料／查東西／單項任務），兩題各 3 發。
REPLACE_SAME = ("這個成員手上的工作，是持續修改同一個成品、需要記得前面討論和改過什麼的一件事嗎？"
                "（相對的是：由一筆一筆彼此獨立的項目組成，換一個新成員從下一筆接著做，也不會失去什麼。）")
REPLACE_LINE = "這個成員是長期負責某一條工作線、工作會一直延續下去的角色，而不是被派去完成某一項任務、某一批資料或某一次查詢，做完交件就結束的嗎？"


def keep_member(log_path, state):
    """回 ({"same": 機率, "line": 機率}, None)；叫不到回 (None, 錯誤)。每一發都記進 judge.jsonl。"""
    questions = {"same": {"type": "noul", "instructions": REPLACE_SAME},
                 "line": {"type": "noul", "instructions": REPLACE_LINE}}
    model = os.environ.get("ROOMS_JUDGE_MODEL", "").strip() or MODEL
    row = {"at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), "kind": "keep_member",
           "requested_model": model, "state": state, "questions": questions}
    started = time.time()
    probs, error = None, None
    try:
        headers = {"Content-Type": "application/json"}
        if _key() and "openrouter.ai" in _url():
            headers["Authorization"] = f"Bearer {_key()}"
        req = urllib.request.Request(_url(), data=request_body(model, state, questions), method="POST", headers=headers)
        with _open(req, timeout=float(os.environ.get("ROOMS_JUDGE_TIMEOUT", "8"))) as resp:
            got = json.loads(resp.read().decode("utf-8"))
        probs = {k: float(got["answers"][k]["noul"]) for k in questions}
        row.update(model=got.get("model"), answers=got["answers"], cost=(got.get("usage") or {}).get("cost"))
    except Exception as exc:          # 叫不到：呼叫的一方不提醒（寧可讓它自己壓縮，也不要把長期成員換掉）
        error = f"{type(exc).__name__}: {exc}"
        row["error"] = error
    row["elapsed"] = round(time.time() - started, 2)
    try:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return probs, error


# 負責人找別房負責人時，該找哪幾房：先只記不用（使用者點名的那幾房就是答案），對得夠準再讓負責人不用點名。
# 題目用寫歌房問判官／台語／發文／預測準確率／代玩五則只換主題的訊息試過，各自翻到對的那一房。
RELAY = "這則訊息問的事或要的東西，「{name}」（{rid}）這間房的主持答得出來、手上有，或跟那間房正在做的事直接相關嗎？只問這一間房。"


def relay_state(rooms, sender, text):
    """rooms：[(房號, 房名, 主持名字, 主持在做什麼, [(誰, 說了什麼)])]，不含發話的那間；sender：(房號, 房名, 主持名字)。
    訊息裡的 @ 拿掉，判官看不到原本點了誰。"""
    lines = ["房間工具裡有這些房，每間有一個主持："]
    for rid, name, host, doing, recent in rooms:
        lines.append(f"\n■ {name}（{rid}），主持 {host}" + (f"：{doing[:120]}" if doing else ""))
        lines += [f"  - {who}：「{' '.join(said.split())[:140]}」" for who, said in recent]
    bare = " ".join(re.sub(r"[@＠]\S+", "", text).split())
    lines += ["", f"剛剛「{sender[1]}」（{sender[0]}）的主持 {sender[2]} 發了這則訊息給別房的主持：", f"「{bare}」"]
    return "\n".join(lines)


def relay_rooms(log_path, state, rooms, meta):
    """問每一房相不相關，回 ({房號: 機率}, None)；叫不到回 (None, 錯誤)。meta（call、room_id、seq、chosen）一起記進 judge.jsonl。"""
    questions = {rid: {"type": "noul", "instructions": RELAY.format(name=name, rid=rid)} for rid, name in rooms}
    model = os.environ.get("ROOMS_JUDGE_MODEL", "").strip() or MODEL
    row = {"at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), "kind": "relay", **meta,
           "requested_model": model, "state": state, "questions": questions}
    started = time.time()
    probs, error = None, None
    try:
        headers = {"Content-Type": "application/json"}
        if _key() and "openrouter.ai" in _url():
            headers["Authorization"] = f"Bearer {_key()}"
        body = request_body(model, state, questions)
        req = urllib.request.Request(_url(), data=body, method="POST", headers=headers)
        with _open(req, timeout=float(os.environ.get("ROOMS_JUDGE_TIMEOUT", "8")) * 2) as resp:
            got = json.loads(resp.read().decode("utf-8"))
        probs = {k: float(got["answers"][k]["noul"]) for k in questions}
        row.update(model=got.get("model"), answers=got["answers"], cost=(got.get("usage") or {}).get("cost"))
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        row["error"] = error
    row["elapsed"] = round(time.time() - started, 2)
    try:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return probs, error


# 成員自己申請上任／卸任負責人：原話查核只證明使用者講過這句，這句是不是「要他當（或不當）那間房的負責人」由這題判。
# 26 組只差一處的配對驗過（當主持／進房看看、去幫忙；@他／@別人；回去當主持／回去；別當主持／去別間幫忙；卸任／休息；
# 加上前文：卸任後「再回去當主持」／「先這樣」、別房缺主持時「你去吧」判那間／判原本那間、「別顧了交給我」／「別一直盯了」）。
# 錯 1 組：「去 R9 帶他們把文案做完」0.38 擋下（帶人做事不一定是當主持，擋了使用者可以直接拖）；最窄的是「別顧了，交給我」0.50。
HOST_TAKE = "{user} 這段話是不是明確要「{x}」本人負責房間「{room}」（{rid}），也就是當那間房的主持、把那間交給他顧？只叫他進那間房、去幫忙、去看看，叫別人負責，或只是提到、問起那間房，都不算。"
HOST_DROP = "{user} 這段話是不是明確要「{x}」本人不再負責房間「{room}」（{rid}），也就是不當那間房的主持、把那間交出來？只叫他暫時離開、去別間幫忙或忙別的、那間還是他顧，或只是提到、問起那間房，都不算。"
HOST_THRESHOLD = 0.5


def host_state(speaker, x, where, said, hosting, context=()):
    """where：這段話在哪說的；hosting：x 現在負責哪間（沒有就空字串）；context：這段話之前的幾則 [(誰, 說了什麼)]。"""
    lines = [f"「{x}」是房間工具裡的一個 AI 對話。" + (f"他現在是{hosting}的主持。" if hosting else "他現在沒有負責任何房間。")]
    if context:
        lines += ["", f"{where.rstrip('裡')}在這之前的對話："] + [f"- {who}：「{' '.join(t.split())}」" for who, t in context]
    lines += ["", f"{speaker} 在{where}說了這段話（訊息裡的 @名字 是他點名的對象）：", f"「{said}」"]
    return "\n".join(lines)


def host(log_path, state, x, room, rid, take):
    """回 (機率, None)；叫不到回 (None, 錯誤)。每一發都記進 judge.jsonl。"""
    q = (HOST_TAKE if take else HOST_DROP).format(user=USER_NAME, x=x, room=room, rid=rid)
    questions = {"host": {"type": "noul", "instructions": q}}
    model = os.environ.get("ROOMS_JUDGE_MODEL", "").strip() or MODEL
    row = {"at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), "kind": "host",
           "take": take, "room_id": rid, "requested_model": model, "state": state, "questions": questions}
    started = time.time()
    prob, error = None, None
    try:
        headers = {"Content-Type": "application/json"}
        if _key() and "openrouter.ai" in _url():
            headers["Authorization"] = f"Bearer {_key()}"
        body = request_body(model, state, questions)
        req = urllib.request.Request(_url(), data=body, method="POST", headers=headers)
        with _open(req, timeout=float(os.environ.get("ROOMS_JUDGE_TIMEOUT", "8"))) as resp:
            got = json.loads(resp.read().decode("utf-8"))
        prob = float(got["answers"]["host"]["noul"])
        row.update(model=got.get("model"), answers=got["answers"], cost=(got.get("usage") or {}).get("cost"))
    except Exception as exc:          # 叫不到就擋：換負責人等得起，不能放錯
        error = f"{type(exc).__name__}: {exc}"
        row["error"] = error
    row["elapsed"] = round(time.time() - started, 2)
    try:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return prob, error


# 遠端成員申請開成員：原話查核只證明使用者講過這句，這句是不是「要它開這個成員、做這件事」由這題判。
# 配對驗過的案例記在 docs/remote-spawn.md。
SPAWN = ("{user} 這段話是不是要「{x}」本人開一個新的 AI 成員來做下面申請裡的工作？"
         "只叫{x}自己做、只是提到或問起要不要開人、說先不要開、要別人去開（包括叫{x}轉告別人去開），"
         "或要開的人做的是另一件事，都不算。")
# 第二題只問「要去開的人是不是它」：只靠第一題時，「請別房主持開」會被當成要它開（0.54～0.57 放行）。兩題取低的。
SPAWN_WHO = ("{user} 這段話裡，要去開新成員的人是不是「{x}」本人？他點名或指的是別人、別間房的主持、別的角色，就不是；"
             "沒點名、直接對{x}說，或點名的就是{x}（名字或它坐的位置），就是。")
SPAWN_THRESHOLD = 0.5


def spawn_state(speaker, x, room, rid, where, said, member, role, text, context=(), seat="", others=()):
    """where：這段話在哪說的；member／role／text：申請要開的成員名字、負責什麼、派工內容；context：這段話之前的幾則；
    seat：x 憑什麼能在這間開成員（「這間房的主持」、「全域角色「常駐」」），讓判官分得出「某某房主持」是不是在說它；
    others：房間工具裡別的職位（叫法和現任），使用者常用職位叫人，判官不知道這些詞是職位時會當成普通的字讀過去。"""
    lines = [f"「{x}」是房間工具裡的一個 AI 對話" + (f"，是{seat}" if seat else "") + f"，在房間「{room}」（{rid}）能開新成員。"
             f"房間工具裡的幫手都是 AI 成員：{speaker} 說派人、找人幫忙、開成員、開個 Codex／Claude，都是開新成員。"]
    if others:
        lines.append(f"房間工具裡別的職位（{speaker} 用這些叫法叫的是別人，不是「{x}」）：" + "、".join(others) + "。")
    if context:
        lines += ["", f"{where.rstrip('裡')}在這之前的對話："] + [f"- {who}：「{' '.join(t.split())}」" for who, t in context]
    lines += ["", f"{speaker} 在{where}說了這段話（訊息裡的 @名字 是他點名的對象）：", f"「{said}」",
              "", f"「{x}」現在申請在房間「{room}」開一個新的 AI 成員：",
              f"- 名字：{member}", f"- 負責：{role}", f"- 派工內容：「{' '.join(text.split())[:600]}」"]
    return "\n".join(lines)


def spawn(log_path, state, x, room_id):
    """回 (機率, None)；叫不到回 (None, 錯誤)。每一發都記進 judge.jsonl。叫不到就擋（開成員等得起，不能放錯）。"""
    questions = {"spawn": {"type": "noul", "instructions": SPAWN.format(user=USER_NAME, x=x)},
                 "who": {"type": "noul", "instructions": SPAWN_WHO.format(user=USER_NAME, x=x)}}
    model = os.environ.get("ROOMS_JUDGE_MODEL", "").strip() or MODEL
    row = {"at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), "kind": "spawn",
           "room_id": room_id, "requested_model": model, "state": state, "questions": questions}
    started = time.time()
    prob, error = None, None
    try:
        headers = {"Content-Type": "application/json"}
        if _key() and "openrouter.ai" in _url():
            headers["Authorization"] = f"Bearer {_key()}"
        req = urllib.request.Request(_url(), data=request_body(model, state, questions), method="POST", headers=headers)
        with _open(req, timeout=float(os.environ.get("ROOMS_JUDGE_TIMEOUT", "8"))) as resp:
            got = json.loads(resp.read().decode("utf-8"))
        prob = min(float(got["answers"][k]["noul"]) for k in questions)
        row.update(model=got.get("model"), answers=got["answers"], cost=(got.get("usage") or {}).get("cost"))
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        row["error"] = error
    row["elapsed"] = round(time.time() - started, 2)
    try:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return prob, error
