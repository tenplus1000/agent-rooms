"""常駐的叫醒檢查（規格 docs/resident-wake.md 第 1 節）：程式定時看一次，不呼叫任何模型。

  A 有新動靜：上次叫醒常駐之後，任何房間或私訊有新的發言、任務、送不到
  B 有停擺的事：沒做完、沒人在做的 Objective（進行中的、擱置的）、看板的卡、看板上使用者同意的列

核心管計時、判斷、叫醒和紀錄。對話有沒有在跑、最後什麼時候有輸出、在不在等額度、acc 的 Objective 只有本機看得到，
由轉送程式在快到時間時收集好送來（dispatch.wake_facts）。沒有轉送程式的核心（例如雲端那套）自己計時，只看核心裡有的紀錄。
常駐也可以自己排時間叫醒自己（wake_at）：到時間由同一套檢查帶著備註叫醒，不看 A、B。
任何「立刻叫醒」都經過 Core._emit，在那裡重算計時（_resident_woke）。
"""
import datetime
import hashlib
import json
import re
import sys
import threading
import time
from collections import defaultdict

from rooms.i18n import tr
from rooms.identity import USER, USER_NAME, in_user_zone, local_time

DEFAULTS = {"every": 20, "quiet": 30, "silent": 60, "again": 2, "stalled": True}
RELAYED_EVERY = 60          # 廠商平台上的常駐，叫一次花對方平台的額度：沒設 N 時拉長
RANGES = {"every": (5, 1440), "quiet": (5, 1440), "silent": (5, 1440), "again": (1, 168)}
NEWS = ("post", "task", "delivery")      # 進出房、上下線、改名、白板這些純狀態通知不算
TICK = 30                   # 核心自己幾秒看一次
FACTS_GRACE = 300           # 有轉送程式的核心：過了時間這麼久它還沒送資料來，就不等了
ROOMS_SHOWN, POSTS_SHOWN, POST_CLIP, TEXT_CLIP = 20, 3, 200, 9000
PUSHED_KEEP = 30 * 86400
AGAIN_MAX = 48              # 同一件沒變化，重提的間隔逐次加倍，最多到這麼多小時
ASK_LIMIT = 4 * 3600        # 最後一則是對使用者說的、他這麼久沒回：分不出是在問他還是報告完就停了，叫常駐去看
DM_HEAD = 60                # 摘要裡的私訊每則只給開頭這麼多字
CARD_ROWS = 5
GREEN, GOAL, CARD, PARKED, YELLOW = range(5)      # B 的先後
LOG_TAIL = 256 * 1024
AT_MAX, AT_NOTE = 50, 1000  # 自己排的叫醒：一個常駐最多同時排幾個、備註幾個字
AT_RETRY = 120              # 到時間它正在跑一輪：隔這麼久再看（每次都要收集本機狀態，不每 30 秒看一次）


def epoch(at):
    try:
        return datetime.datetime.fromisoformat(at).timestamp()
    except (TypeError, ValueError):
        return 0.0


def clip(text, limit=POST_CLIP):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit] + "…"


def lasted(seconds):
    minutes = int(seconds // 60)
    return (tr("{0} 分鐘", minutes) if minutes < 120 else tr("{0} 小時", minutes // 60) if minutes < 2880
            else tr("{0} 天", minutes // 1440))


class WakeCheck:
    """Core 的一部分；底下「拿著鎖」的方法由呼叫的人先鎖 self.cond。"""

    wake_clock = staticmethod(time.time)      # 測試換成假時鐘

    # ── 設定 ──

    def wake_settings(self):
        """stored 只有使用者填過的欄位；defaults 是現在這個常駐沒填時用的；day 是過去 24 小時的次數。"""
        with self.cond:
            stored = dict(self.state.get("settings", {}).get("wake_check") or {})
            sid = next(iter(self._residents()), None)
            defaults = dict(DEFAULTS, every=self._wake_every(sid))
            residents = [{"session": s, "name": self.name_of(s), "vendor": self._vendor(s),
                          "set": (self.state.get("resident_vendor") or {}).get(s)} for s in self._residents()]
        return {"stored": stored, "defaults": defaults, "day": self._wake_day(), "residents": residents}

    def _vendor(self, sid):
        """這個常駐在不在廠商平台上（Slack、網址叫醒）：內容會送到對方那裡，叫一次花對方的額度。使用者設過就照他設的。
        轉送程式還沒回報時（核心剛重啟）照上次存的，不會有一小段時間把廠商的當成自己的。"""
        chosen = (self.state.get("resident_vendor") or {}).get(sid)
        relays = self.state.get("resident_relays") or {} if self._dm_relays is None else self._dm_relays
        return chosen if chosen is not None else relays.get(sid) in ("slack", "fire")

    def set_resident_vendor(self, actor, session, vendor):
        """vendor：True 廠商的、False 使用者自己的、None 自動判斷。"""
        from rooms.core import RoomError
        if actor != USER:
            raise RoomError(tr("只有使用者能改常駐的類別"), 403)
        if vendor is not None and type(vendor) is not bool:
            raise RoomError(tr("常駐的類別只有自動、自己的、廠商"))
        with self.cond:
            if session not in self._residents():
                raise RoomError(tr("{0} 不是常駐", self.name_of(session)), 404)
            chosen = self.state.setdefault("resident_vendor", {})
            if vendor is None:
                chosen.pop(session, None)
            else:
                chosen[session] = vendor
            self._commit()
        return self.wake_settings()

    def set_wake_settings(self, actor, settings):
        from rooms.core import RoomError
        if actor != USER:
            raise RoomError(tr("只有使用者能改叫醒檢查"), 403)
        if settings is not None and not isinstance(settings, dict):
            raise RoomError(tr("叫醒檢查的設定要是 {every, quiet, silent, again, stalled}"))
        new = {}
        for key, value in (settings or {}).items():
            if value in (None, ""):
                continue
            if key == "stalled":
                if type(value) is not bool:
                    raise RoomError(tr("「看有沒有停擺的事」只有開和關"))
            elif key in RANGES:
                low, high = RANGES[key]
                if type(value) is not int or not (low <= value <= high or key == "every" and value == 0):
                    raise RoomError(tr("這一格請填 {0} 到 {1} 的整數", low, high) + (tr("，或填 0 關掉檢查") if key == "every" else ""))
            else:
                raise RoomError(tr("不認得的叫醒檢查設定：{0}", key))
            new[key] = value
        with self.cond:
            store = self.state.setdefault("settings", {})
            if new:
                store["wake_check"] = new
            else:
                store.pop("wake_check", None)
            self._commit()
        return self.wake_settings()

    def _wake_every(self, sid):
        return RELAYED_EVERY if sid and self._vendor(sid) else DEFAULTS["every"]

    def _wake_conf(self, sid):
        return {**DEFAULTS, "every": self._wake_every(sid), **(self.state.get("settings", {}).get("wake_check") or {})}

    # ── 常駐自己排的叫醒 ──

    def _wake_at_time(self, text):
        """HH:MM（今天過了就是明天）或 ISO 日期時間；沒帶時區的照使用者時區。回時間戳。"""
        from rooms.core import RoomError
        text, now = str(text or "").strip(), self.wake_clock()
        try:
            if re.fullmatch(r"\d{1,2}:\d{2}", text):
                hour, minute = map(int, text.split(":"))
                today = in_user_zone(datetime.datetime.fromtimestamp(now, datetime.timezone.utc)).replace(tzinfo=None)
                day = today.replace(hour=hour, minute=minute, second=0, microsecond=0)
                return next(t for n in range(3) if (t := in_user_zone(day + datetime.timedelta(days=n)).timestamp()) > now)
            if not re.match(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", text):      # 只寫日期的不猜幾點
                raise ValueError
            at = in_user_zone(datetime.datetime.fromisoformat(re.sub(r"[Zz]$", "+00:00", text))).timestamp()
        except (ValueError, OverflowError, OSError):
            raise RoomError(tr("時間要寫成 14:00，或 2026-12-26T09:00（可以帶時區，沒帶就照使用者的時區）"))
        if at <= now:
            raise RoomError(tr("這個時間已經過了：{0}", self._wake_at_text(at)))
        return at

    @staticmethod
    def _wake_at_text(at):
        return in_user_zone(datetime.datetime.fromtimestamp(at, datetime.timezone.utc)).isoformat(timespec="minutes")

    def _wake_at_rows(self, actor):
        """拿著鎖。這個常駐排的、還沒叫的，照時間排。"""
        from rooms.core import RoomError
        if actor not in self._residents():
            raise RoomError(tr("只有常駐能排叫醒，排的是叫醒自己"), 403)
        return sorted((r for r in self.state.get("wake_at", ()) if r["session"] == actor), key=lambda r: r["ts"])

    def _wake_at_view(self, row):
        return {"id": row["id"], "at": self._wake_at_text(row["ts"]), "note": row["note"]}

    def wake_at_list(self, actor):
        with self.cond:
            return [self._wake_at_view(r) for r in self._wake_at_rows(actor)]

    def wake_at(self, actor, at, note):
        from rooms.core import RoomError
        note = str(note or "").strip()
        with self.cond:
            mine = self._wake_at_rows(actor)
            if not note:
                raise RoomError(tr("要寫備註：到時間會附在叫醒的內容裡"))
            if len(note) > AT_NOTE:
                raise RoomError(tr("備註最多 {0} 個字", AT_NOTE))
            if len(mine) >= AT_MAX:
                raise RoomError(tr("最多同時排 {0} 個，先取消幾個", AT_MAX))
            ts = self._wake_at_time(at)
            self.state["wake_at_seq"] = self.state.get("wake_at_seq", 0) + 1
            row = {"id": f"W{self.state['wake_at_seq']}", "session": actor, "ts": ts, "note": note}
            self.state.setdefault("wake_at", []).append(row)
            self._commit()
            return self._wake_at_view(row)

    def wake_at_cancel(self, actor, wake_id):
        from rooms.core import RoomError
        with self.cond:
            hit = next((r for r in self._wake_at_rows(actor) if r["id"] == str(wake_id or "").strip().upper()), None)
            if not hit:
                raise RoomError(tr("你沒有排這個叫醒：{0}", wake_id), 404)
            self.state["wake_at"].remove(hit)
            self._commit()
            return self._wake_at_view(hit)

    def _wake_at_due(self, sid, now):
        """拿著鎖。這個常駐到時間的，照時間排。備註太多一次放不下的（內容有長度上限），留到下一次。"""
        due = sorted((r for r in self.state.get("wake_at", ()) if r["session"] == sid and r["ts"] <= now), key=lambda r: r["ts"])
        size = 0
        return [r for r in due if (size := size + len(r["note"])) <= TEXT_CLIP // 2]

    def _wake_at_ready(self, sid, now, grace=0):
        """拿著鎖。該為到時間的看一次了嗎（過了 grace 秒才算）。現在叫不了它的（下線、勿擾、上一則還沒送到…）先留著，
        從叫得了的那一刻起算 grace：要給轉送程式時間回報它是不是正在跑。"""
        due = self._wake_at_due(sid, now)
        if not due:
            return False
        rec = self._wake_record(sid, now)
        if self._wake_blocked(sid):
            rec["retry"] = now
            return False
        return now - max(due[0]["ts"], rec.get("retry", 0)) >= grace

    # ── 計時 ──

    def _residents(self):
        return [sid for sid, g in self._globals().items() if g["kind"] == "resident" and sid in self.state["agents"]]

    def _last_seqs(self):
        return {rid: rows[-1]["seq"] for rid, rows in self.events.items() if rows}

    def _wake_record(self, sid, now):
        """woke／checked：上次叫醒、上次檢查；marks：叫醒那一刻各房到第幾則（A 從這裡算）；
        told：上次給它摘要時到第幾則（立刻叫醒只送那一則，中間漏看的下次摘要要補上）；pushed：為哪幾件停擺的事叫過它。"""
        book = self.state.setdefault("wake_check", {})
        if sid not in book:             # 第一次：從現在起算，以前的紀錄不倒給它
            last = self._last_seqs()
            book[sid] = {"woke": now, "checked": 0, "marks": last, "told": dict(last), "pushed": {}}
        return book[sid]

    def _resident_woke(self, sid):
        """叫醒了常駐（拿著鎖）：計時從這一刻重算。"""
        now = self.wake_clock()
        self._wake_record(sid, now).update(woke=now, marks=self._last_seqs())

    def _woken_by(self, agent, rows):
        """送到他手上的這一批裡，叫醒他的如果全是順帶讓他知道的（fyi），記下時間：看完沒說話就結束的那一輪不算在做事，
        他最後的動靜算到這之前。真的有人找他、或他自己發言，就清掉（發言見 Core._emit）。一連好幾次只留第一次的時間。"""
        wakes = [e for e in rows if agent["session"] in e.get("wake", ())]
        if any(agent["session"] not in (e.get("fyi") or ()) for e in wakes):
            agent.pop("passive", None)
        elif wakes:
            agent.setdefault("passive", self.wake_clock())

    def _wake_note(self, wake):
        """Core._emit 每寫一則就呼叫：這則叫醒了常駐就重算。"""
        for sid in self._residents() if wake else ():
            if sid in wake:
                self._resident_woke(sid)

    def _wake_overdue(self, sid, now):
        """過了該檢查的時間幾秒；還沒到是負的，關掉了是 None。"""
        every = self._wake_conf(sid)["every"]
        rec = self._wake_record(sid, now)
        return now - max(rec["woke"], rec["checked"]) - every * 60 if every else None

    def _regular_ready(self, sid, now, grace=0):
        late = self._wake_overdue(sid, now)
        return late is not None and late >= grace

    def wake_due(self):
        """轉送程式問：到檢查時間了嗎，要收集哪些對話的狀態。別人標下線的（做完了）和收起來的不用看。
        look：一定要看的（常駐本人、跟已同意的列有關的）；其他的有進行中的 Objective 才要看，讀紀錄檔很慢。
        teams：負責人有 Objective 時，他房裡的成員也要看。passive：從什麼時候起只是被順帶通知（見 _woken_by）。"""
        with self.cond:
            now, residents = self.wake_clock(), self._residents()
            due = [sid for sid in residents if self._regular_ready(sid, now) or self._wake_at_ready(sid, now)]
            if not due:
                return {"due": False, "sessions": [], "look": [], "teams": {}, "passive": {}}
            sessions, look, teams = set(due), set(due), {}
            if any(self._wake_conf(sid)["stalled"] and self._wake_conf(sid)["every"] for sid in due):
                sessions |= {sid for sid in self.state["agents"] if not self._finished(sid)}
                teams = {sid: team for sid in sessions if (team := self._team(sid))}
                look |= {sid for _, rooms in self._open_cards() for sid in self._room_people(rooms)}
                look |= {sid for _, _, row, rooms in self._approved_rows() for sid in self._row_people(row, rooms)}
            return {"due": True, "sessions": sorted(sessions), "look": sorted(look), "teams": teams,
                    "passive": {sid: at for sid in sessions if (at := self.state["agents"][sid].get("passive"))}}

    def start_wake_checks(self):
        def loop():
            while True:
                time.sleep(TICK)
                try:
                    self.wake_tick()
                except Exception as error:          # noqa: BLE001 — 這條執行緒停了就再也不會檢查
                    print("wake check:", repr(error), file=sys.stderr, flush=True)
        threading.Thread(target=loop, daemon=True, name="wake-check").start()

    def wake_tick(self):
        """核心自己的計時。有轉送程式就等它帶資料來，等太久才自己看。"""
        grace = 0 if self._dm_relays is None else FACTS_GRACE
        with self.cond:
            now = self.wake_clock()
            if not any(self._regular_ready(sid, now, grace) or self._wake_at_ready(sid, now, grace) for sid in self._residents()):
                return []
        from rooms import quota
        return self.wake_check(None, grace=grace, quota=quota.wake_lines())      # 查額度可能要等幾十秒：不能拿著鎖查

    # ── 檢查 ──

    def wake_check(self, facts=None, grace=0, quota=None):
        """到時間的常駐各檢查一次。facts：{session: {running, last, quota, objective}}，見 dispatch.wake_facts；
        None 是沒有轉送程式的資料。quota：額度表的每一行（quota.wake_lines），只附在摘要裡，不影響叫不叫。回每個常駐這次的結果，同一份也記進 wake_checks.jsonl。"""
        done = []
        with self.cond:
            now = self.wake_clock()
            for sid in self._residents():
                regular = self._regular_ready(sid, now, grace)
                if not regular and not self._wake_at_ready(sid, now, grace):
                    continue
                rec, timed = self._wake_record(sid, now), self._wake_at_due(sid, now)
                again = not regular and rec.get("held")      # 為同一個到時間的又看一次，它還在跑：不重複記
                if regular:
                    rec["checked"] = now
                got = self._wake_one(sid, now, facts, quota, timed)
                rec["held"] = got["result"] == "skipped" and bool(timed)
                if rec["held"]:
                    rec["retry"] = now + AT_RETRY
                    if again:
                        continue
                row = {"at": local_time(datetime.datetime.fromtimestamp(now, datetime.timezone.utc).isoformat()), "ts": round(now),
                       "session": sid, "name": self.name_of(sid), **got}
                with (self.data / "wake_checks.jsonl").open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                done.append(row)
            if done:
                self._commit()
        return done

    def _wake_blocked(self, sid):
        """核心自己就看得出現在叫不了它的原因；叫得了是空字串。"""
        agent = self.state["agents"][sid]
        desk = next((r for r in self.state["rooms"].values() if r.get("desk") == sid), {})
        return (tr("它下線了") if agent.get("off") else tr("它開著勿擾") if agent["dnd"]
                else tr("它的專屬管道暫停中") if desk.get("paused")
                else tr("上一次叫醒它的訊息還沒送到") if any(sid in e.get("wake", ()) for e in self.pending(sid)[1]) else "")

    def _wake_one(self, sid, now, facts, quota=None, timed=()):
        """timed：它自己排的、到時間的（_wake_at_due）。有就一定叫；定時檢查關著（N 填 0）時不帶 A、B。"""
        conf, rec = self._wake_conf(sid), self._wake_record(sid, now)
        why = tr("它正在跑一輪") if ((facts or {}).get(sid) or {}).get("running") else self._wake_blocked(sid)
        if why:
            return {"result": "skipped", "why": why}
        watch = bool(conf["every"])
        news = self._wake_news(sid, rec["marks"]) if watch else {}
        stalled, note = [], ""
        if not watch:
            note = tr("定時檢查關著")
        elif not conf["stalled"]:
            note = tr("停擺檢查關著")
        elif facts is None and self._dm_relays is not None:
            note = tr("轉送程式沒有送資料來，這次不看停擺")
        else:
            stalled = self._stalled(sid, now, facts or {}, conf, rec["pushed"])
        count = sum(len(rows) for rows in news.values())
        if not count and not stalled and not timed:
            return {"result": "quiet", "why": note or tr("沒有新動靜，也沒有停擺的事")}
        room_id, _ = self._desk_room(USER, sid)
        self._emit(room_id, "notice", "", from_name=tr("房間"), wake=[sid], wake_check=True,
                   text=self._wake_text(sid, self._wake_news(sid, rec["told"]) if watch else {}, stalled, conf, timed) + self._wake_extra(quota))
        if watch:
            rec["told"] = self._last_seqs()
        if timed:
            self.state["wake_at"] = [r for r in self.state["wake_at"] if r not in timed]
        rec["pushed"] = {k: p for k, p in rec["pushed"].items() if now - p["at"] < PUSHED_KEEP}
        for s in stalled:
            before = rec["pushed"].get(s["key"]) or {}
            rec["pushed"][s["key"]] = {"at": now, "sig": s["sig"], "n": before.get("n", 1) + 1 if before.get("sig") == s["sig"] else 1}
        why = tr("、").join(([tr("{0} 個自己排的時間到了", len(timed))] if timed else []) + ([tr("{0} 則新動靜", count)] if count else []) + ([tr("{0} 件停擺", len(stalled))] if stalled else []))
        return {"result": "woke", "why": why + (tr("；{0}", note) if note else ""), "news": count,
                **({"wake_at": [r["id"] for r in timed]} if timed else {}),
                "stalled": [{"key": s["key"], "why": s["why"], **({"stale": True} if s["tier"] == YELLOW else {})} for s in stalled]}

    # ── A：新動靜 ──

    def _wake_news(self, sid, marks):
        """{房號: 這之後的新動靜}。它自己的、已經直接送給它的（wake 有它）、從別房轉來的副本不算。"""
        news = {}
        for rid, rows in self.events.items():
            if rid not in self.state["rooms"]:
                continue
            found = []
            for e in reversed(rows):
                if e["seq"] <= marks.get(rid, 0):
                    break
                if e["type"] in NEWS and not e.get("background") and e["from"] != sid and sid not in e.get("wake", ()) and e.get("via") not in self.state["rooms"]:
                    found.append(e)
            if found:
                news[rid] = found[::-1]
        return news

    # ── B：停擺 ──

    def _finished(self, sid):
        """別人（負責人、使用者）標下線的是做完了；收起來的也是。自己下線的（視窗關了）不算做完。"""
        agent = self.state["agents"][sid]
        off = agent.get("off")
        return bool(agent.get("shelved")) or bool(off) and off.get("by") != sid

    def _approved_rows(self):
        """看板上使用者同意、還沒做完的列：(卡, 第幾列, 列, 它的房)。在等前一張卡做完的還不能動，不算。"""
        found = []
        for card in self._plan()["cards"].values():
            if card.get("status") in ("ready", "done") or card.get("after"):
                continue
            for n, row in enumerate(card.get("rows") or (), 1):
                if row.get("approved") and row.get("status") not in ("ready", "done"):
                    rooms = [row["room"]] if row.get("room") else card.get("rooms") or ()
                    found.append((card, n, row, [r for r in rooms if r in self.state["rooms"]]))
        return found

    def _asked_user(self):
        """在等使用者的對話：最後一則發言是對使用者說的（私訊他，或標了他），他之後還沒在那間房、或跟它的私訊裡回過。
        回 {session: 那則的時間}；直接在視窗裡回的核心看不到，由轉送程式帶 typed 來比。"""
        said, replied, dms = {}, defaultdict(list), {r["dm"]: r["room_id"] for r in self.state["rooms"].values() if r.get("dm")}
        for rid, rows in self.events.items():
            if rid not in self.state["rooms"]:
                continue
            for e in rows:
                if e["type"] != "post" or e.get("background") or e.get("via") in self.state["rooms"]:      # 私訊裡的背景不是在問他；轉到別房的副本不算，看原本那則
                    continue
                if e["from"] == USER:
                    if not e.get("notebook"):
                        replied[rid].append((epoch(e["at"]), e["seq"]))
                elif e["from"] and epoch(e["at"]) >= said.get(e["from"], (0,))[0]:
                    said[e["from"]] = (epoch(e["at"]), e["seq"], rid, bool(e.get("dm")) or USER in (e.get("mentions") or ()))
        asked = {}
        for sid, (at, seq, rid, to_user) in said.items():
            same = replied[rid][-1:]
            private = replied[dms[sid]][-1:] if dms.get(sid) and dms[sid] != rid else []
            if to_user and not any(n > seq for _, n in same) and not any(t >= at for t, _ in private):
                asked[sid] = at
        return asked

    def _row_people(self, row, rooms):
        """這一列該由誰做：掛了任務就是接任務的人，不然是那幾間房的負責人和成員。做完下線的不算。"""
        holder = (self.state["tasks"].get(row.get("task") or "") or {}).get("holder")
        return self._room_people(rooms, [holder] if holder else None)

    def _open_cards(self):
        """看板上還沒開始、進行中的卡：(卡, 它的房)。在等前一張卡的不算；卡住、可以結案的在等使用者，也不算。"""
        found = []
        for card in self._plan()["cards"].values():
            if card.get("status") in ("todo", "doing") and not card.get("after"):
                rows = [r.get("room") for r in card.get("rows") or () if r.get("status") != "done"]
                found.append((card, [r for r in dict.fromkeys([*(card.get("rooms") or ()), *rows]) if r in self.state["rooms"]]))
        return found

    def _room_people(self, rooms, sids=None):
        sids = sids or [s for r in rooms for s in [self.state["rooms"][r].get("owner"), *self._members(r)]]
        return [s for s in dict.fromkeys(sids) if s in self.state["agents"] and not self._finished(s)]

    def _team(self, sid):
        """這個對話負責的房裡的其他成員：他派了工在等，成員在做就是有人在做。做完下線的不算。"""
        return [s for r in self.state["rooms"].values() if r["owner"] == sid and not r.get("dm")
                for s in self._members(r["room_id"]) if s != sid and not self._finished(s)]

    def _doing_state(self, sid, now, facts, conf, spoke, asked):
        """這個對話現在算什麼，和最後動靜的時間：busy 在做（或停不到 M 分）、hung 在跑但 K 分沒輸出、quota 等額度、
        away 只在另一台而那台關著、asked 在等使用者回答、unanswered 等他超過 ASK_LIMIT、idle 停了。spoke：各對話最後發言的時間；asked 見 _asked_user。"""
        fact = facts.get(sid) or {}
        seen = fact.get("last") or 0
        if not fact.get("running") and fact.get("active") is not None:
            seen = fact["active"]               # 之後只是被順帶通知、沒說話：不算動靜
        last = max(seen, epoch(spoke.get(sid)))
        silent = bool(last) and now - last >= conf["silent"] * 60
        if fact.get("running") and not silent:
            return "busy", last
        if sid in asked and (fact.get("typed") or 0) < asked[sid]:
            return ("asked" if now - asked[sid] < ASK_LIMIT else "unanswered"), last
        if fact.get("running"):
            return "hung", last
        if (fact.get("quota") or 0) > now:
            return "quota", last
        if sid not in facts and self._dm_reach(sid) == "self" and not self._online(self.state["agents"][sid]):
            return "away", last
        return ("idle" if now - last >= conf["quiet"] * 60 else "busy"), last

    def _stalled(self, me, now, facts, conf, pushed, seen=None):
        """現在該為它叫醒常駐的事，照先後排：[{key, sig, text, why, tier}]。
        黃色（同意之後文字被別人改過）最後；綠色的列還有停擺時不提它，停擺但還沒到重提時間的也算有。
        seen 給清單就把每個候選判成什麼、為什麼都記進去（查判得對不對用）。"""
        spoke, user_spoke = {}, {}              # 各對話、各房裡使用者最後發言的時間（房裡的發言照時間排，後面蓋前面）
        for rid, rows in self.events.items():
            for e in rows:
                if e["type"] in ("post", "task") and not e.get("background"):
                    if e["from"] == USER:
                        user_spoke[rid] = e["at"]
                    elif e["from"] and e["at"] > spoke.get(e["from"], ""):
                        spoke[e["from"]] = e["at"]
        ago = lambda since: lasted(now - since)
        asked = self._asked_user()

        state = lambda sid: self._doing_state(sid, now, facts, conf, spoke, asked)

        def look(sids, since, leads=()):
            """這些對話有沒有人在做：回 (停擺了嗎, 為什麼, 最後動靜)。
            leads：帶頭的（負責人）；他在等使用者，整件就是在等使用者，成員閒著不算停擺。"""
            got = {sid: state(sid) for sid in sids}
            last = max([since] + [t for _, t in got.values()])
            of = lambda kind, among=got: [s for s in among if s in got and got[s][0] == kind]
            names = lambda sids: tr("、").join(self.name_of(s) for s in list(sids)[:5]) + (tr("等 {0} 個", len(sids)) if len(sids) > 5 else "")
            if of("busy"):
                return False, tr("{0} 在做，最後動靜 {1}前", names(of("busy")), ago(max(got[s][1] for s in of("busy")))), last
            if of("quota"):
                return False, tr("{0} 在等額度重置", names(of("quota"))), last
            if of("asked", leads) or got and len(of("asked")) + len(of("away")) == len(got):
                waits = of("asked", leads) or of("asked")
                return False, tr("{0} 在等 {1} 回答", names(waits), USER_NAME) if waits else tr("{0} 只在另一台電腦，那台關著", names(got)), last
            if now - since < conf["quiet"] * 60:
                return False, tr("{0}前才設定或改過", ago(since)), last
            if of("hung"):
                return True, tr("{0} 的程序在跑，但 {1}沒有任何輸出", names(of("hung")), ago(max(got[s][1] for s in of("hung")))), last
            if of("unanswered", leads):
                who = of("unanswered", leads)
                return True, tr("{0} 最後一則是對 {1} 說的，{2}沒有回音：看是真的在等，還是停了", names(who), USER_NAME, ago(max(asked[s] for s in who))), last
            return True, tr("{0} 停了 {1}", names(got), ago(last)) if got else tr("沒有人負責，{0}沒有動靜", ago(last)), last

        found = []
        judged = lambda key, text, verdict, why: seen.append({"key": key, "text": text, "verdict": verdict, "why": why}) if seen is not None else None

        def add(tier, key, sig, text, why, rank=0):
            before = pushed.get(key) or {}
            wait = min(conf["again"] * 2 ** min(before.get("n", 1) - 1, 10), max(AGAIN_MAX, conf["again"])) if before.get("sig") == sig else 0
            again = before.get("at", 0) + wait * 3600
            judged(key, text, "stalled" if now >= again else "told", why)
            if now >= again:
                found.append({"key": key, "sig": sig, "text": text, "why": why, "tier": tier, "rank": rank})

        green = False                      # 綠色的列有停擺的
        for card, n, row, rooms in self._approved_rows():
            approved = row["approved"] if isinstance(row["approved"], dict) else {}
            stale = approved.get("state") == "stale"          # 沒有 state 的是綠色
            tier = YELLOW if stale else GREEN
            since = max(epoch(row.get("at")), epoch(approved.get("at")))
            key = f"plan:{card['id']}:{hashlib.sha1(row['text'].encode()).hexdigest()[:10]}"
            text = tr("看板 {0} 第 {1} 列「{2}」", card["id"], n, clip(row["text"], 1000 if stale else POST_CLIP)) + (
                tr("（{0}）", tr("、").join(rooms)) if rooms else "")
            if stale:                       # 新舊都給全文，常駐才比得出改了什麼
                text += tr("（黃色：同意之後被 {0} 改過，同意時寫的是「{1}」）", self.name_of(approved.get("changed_by") or "?"),
                           clip(approved.get("old_text"), 1000))
            if "blocked" in (row.get("status"), card.get("status")):
                # 在等使用者：為它叫一次讓常駐去問，之後要等使用者在相關的房或跟常駐講過話才再提
                before = pushed.get(key + ":blocked")
                talk = [r["room_id"] for r in self.state["rooms"].values() if me in (r.get("dm"), r.get("desk"))]
                said = max([epoch(user_spoke.get(r)) for r in rooms + talk], default=0)
                why = tr("標了卡住，在等 {0} 決定", USER_NAME)
                if now - since >= conf["quiet"] * 60 and not (before and said <= before["at"]):
                    add(tier, key + ":blocked", f"blocked:{int(said)}", text, why)
                else:
                    judged(key, text, "waiting", why)
                continue
            hit, why, last = look(self._row_people(row, rooms), since, [self.state["rooms"][r].get("owner") for r in rooms])
            if hit:
                green = green or not stale
                add(tier, key, f"{row.get('status')}:{int(last)}", text, why)
            else:
                judged(key, text, "ok", why)

        for sid, fact in facts.items():
            goal = (fact or {}).get("objective") or {}
            if not goal.get("text") or sid not in self.state["agents"] or self._finished(sid):
                continue
            key, text = f"objective:{sid}:{goal.get('id') or goal['text'][:40]}", tr("{0} 的 Objective「{1}」", self.name_of(sid), clip(goal["text"]))
            hit, why, last = look([sid, *self._team(sid)], goal.get("since") or 0, [sid])
            if hit:
                add(GOAL, key, str(int(last)), text, why)
            else:
                judged(key, text, "ok", why)

        for card, rooms in self._open_cards():
            key, text = f"card:{card['id']}", self._card_text(card, rooms)
            hit, why, _ = look(self._room_people(rooms), epoch(card.get("at")), [self.state["rooms"][r].get("owner") for r in rooms])
            if hit:
                # 變化只看卡本身：房裡做別的事又停下來，不算這張卡有變化
                add(CARD, key, hashlib.sha1(text.encode()).hexdigest()[:16], text, why if rooms else tr("沒有房間，還沒有人接"),
                    min((card.get("rank") or {}).values(), default=999))
            else:
                judged(key, text, "ok", why)

        for sid, fact in facts.items():
            agent = self.state["agents"].get(sid)
            for item in (fact or {}).get("parked") or () if agent and not agent.get("off") and not agent.get("shelved") else ():
                add(PARKED, f"parked:{sid}:{item.get('id') or item['text'][:40]}", str(int(item.get("since") or 0)),
                    tr("{0} 擱置的 {1}「{2}」", self.name_of(sid), item.get("label", ""), clip(item["text"])),
                    tr("擱置 {0}（{1}），理由：{2}", ago(item.get("since") or 0), self._wake_time(item.get("since")), clip(item.get("reason")) or tr("沒有寫")))

        return sorted((s for s in found if not (s["tier"] == YELLOW and green)), key=lambda s: (s["tier"], s["rank"]))

    def _card_text(self, card, rooms):
        """卡名、狀態、優先，和還沒結案的前幾列；同意的標綠、同意後被改過的標黃。"""
        from rooms.core import PLAN_STATUSES
        lines = [tr("看板 {0}「{1}」（{2}，{3}）", card["id"], clip(card["title"]), tr(PLAN_STATUSES[card["status"]]), self.plan_rank_text(card))]
        rows = [(n, r) for n, r in enumerate(card.get("rows") or (), 1) if r.get("status") != "done"]
        for n, r in rows[:CARD_ROWS]:
            approved = r.get("approved") or {}
            mark = "" if not approved else tr("〔黃：同意後改過〕") if isinstance(approved, dict) and approved.get("state") == "stale" else tr("〔綠：已同意〕")
            lines.append(tr("    {0}. {1}{2}（{3}）", n, mark, clip(r["text"], 100), tr(PLAN_STATUSES.get(r.get("status"), ""))))
        if len(rows) > CARD_ROWS:
            lines.append(tr("    還有 {0} 列", len(rows) - CARD_ROWS))
        return "\n".join(lines)

    @staticmethod
    def _wake_time(ts):
        return local_time(datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat()) if ts else "?"

    # ── 給常駐看的內容與紀錄 ──

    @staticmethod
    def _stalled_line(s):
        first, *rest = s["text"].split("\n")            # 卡有好幾行：原因跟在卡名後面
        return "\n".join([tr("- {0}：{1}", first, s["why"])] + rest)

    def _wake_text(self, me, news, stalled, conf, timed=()):
        lines = [tr("〔叫醒檢查〕程式定時檢查後叫醒你，不是有人找你。沒有要處理的就不用回話。")]
        if timed:
            lines.append(tr("你自己排的叫醒，時間到了："))
            lines += [tr("- {0}（{1}）：{2}", r["id"], self._wake_time(r["ts"]), r["note"]) for r in timed]
        heads = {GREEN: tr("{0} 同意了、還沒做完、現在沒人在做的列：", USER_NAME), GOAL: tr("進行中的 Objective，現在沒人在做："),
                 CARD: tr("看板上還沒做完、現在沒人在做的卡："), PARKED: tr("擱置中的 Objective（先看理由，再決定要不要提）："),
                 YELLOW: tr("黃色的列（{0} 同意之後文字被改過，不等於同意現在的內容；先比對再看狀況處理）：", USER_NAME)}
        for tier, head in heads.items():
            rows = [s for s in stalled if s["tier"] == tier]
            if rows:
                lines += [head] + [self._stalled_line(s) for s in rows]
        if stalled:
            lines.append(tr("同一件沒有變化的話，再提的間隔逐次加倍（{0} 小時起，最多 {1} 小時）。", conf["again"], max(AGAIN_MAX, conf["again"])))
        if news:
            lines.append(tr("上次給你摘要之後的動靜："))
            newest = sorted(news.items(), key=lambda kv: kv[1][-1]["at"], reverse=True)
            local = not self._vendor(me)       # 廠商常駐的內容會送到對方平台：私訊只給誰、幾則
            for rid, rows in newest[:ROOMS_SHOWN]:
                who = {}
                for e in rows:
                    who[e["from_name"]] = who.get(e["from_name"], 0) + 1
                room = self.state["rooms"][rid]
                lines.append(tr("■ {0}（{1}）：{2}", room["name"], rid, tr("、").join(tr("{0} {1} 則", n, c) for n, c in who.items())))
                if room.get("dm"):
                    if local:
                        lines[-1] += (tr("（全文用 dm-read {0} 讀）", self.name_of(room["dm"])) if self._dm_reach(me) == "window"
                                      else tr("（全文用 GET /api/dm/read?session={0} 讀）", room["dm"]))
                        lines += [tr("  {0} {1}：{2}", local_time(e["at"]), e["from_name"], self._dm_head(e)) for e in rows[-POSTS_SHOWN:]]
                    continue
                lines += [tr("  {0} {1}：{2}", local_time(e["at"]), e["from_name"], self._wake_line(e)) for e in rows[-POSTS_SHOWN:]]
            if len(newest) > ROOMS_SHOWN:
                lines.append(tr("還有 {0} 間也有動靜，沒有列出。", len(newest) - ROOMS_SHOWN))
        text = "\n".join(lines)
        return text if len(text) <= TEXT_CLIP else text[:TEXT_CLIP] + tr("…（太長，後面省略）")

    def _wake_extra(self, quota):
        """每次叫醒都附在最後的資料：額度表、生效中的全域公告。接在截短之後，動靜再多也不會被省略掉。"""
        from rooms.cli import notice_lines
        notices = notice_lines({"announcements": self._notices_in_force()})
        return "\n".join(["", tr("帳號額度："), *("- " + row for row in quota or [tr("這次沒有額度資料")]),
                          *(notices or [tr("全域公告：現在沒有")])])

    @staticmethod
    def _dm_head(e):
        """私訊只給第一行的開頭。"""
        text = str(e.get("text") or e.get("detail") or "").strip()
        head = text.split("\n")[0].strip()
        return (head[:DM_HEAD] + ("…" if len(head) > DM_HEAD or head != text else "")) or tr("（附件）")

    def dm_read(self, actor, session, since=0, limit=50, before=None):
        """常駐讀使用者跟某個成員的私訊全文（只讀，不含收合的背景）。只給使用者自己的常駐，從遠端入口用鑰匙來的也行：其他全域角色、廠商平台上的常駐都不行。"""
        from rooms.core import RoomError
        with self.cond:
            if actor not in self._residents() or self._vendor(actor):
                raise RoomError(tr("只有使用者自己的常駐能讀別人的私訊（廠商平台上的不行）"), 403)
            self._agent(session)
            room = self._dm_room(session)
            rows = [e for e in self.events.get(room["room_id"], ()) if e["seq"] > since and (before is None or e["seq"] < before)
                    and not e.get("background")] if room else []
            limit = max(1, min(int(limit), 200))
            return [dict(e) for e in (rows[:limit] if since else rows[-limit:])]

    @staticmethod
    def _wake_line(e):
        if e["type"] == "task":
            return clip(tr("任務 {0} {1}（{2}）{3}", e["task_id"], e["action"], e["status"], e["objective"]))
        if e["type"] == "delivery":
            return clip(tr("〔送不到〕{0}", e.get("detail", "")))
        return clip(e.get("text")) or tr("（附件）")

    def _wake_day(self):
        """過去 24 小時檢查幾次、叫醒幾次（只讀紀錄檔尾端）。"""
        rows, since = [], self.wake_clock() - 86400
        try:
            with open(self.data / "wake_checks.jsonl", "rb") as fh:
                fh.seek(max(0, fh.seek(0, 2) - LOG_TAIL))
                lines = fh.read().decode("utf-8", "replace").splitlines()
        except OSError:
            lines = []
        for line in lines:
            try:
                row = json.loads(line)
                if row["ts"] >= since:
                    rows.append(row["result"])
            except (ValueError, KeyError, TypeError):
                continue
        return {"checks": len(rows), "woke": rows.count("woke")}
