"""背景 Claude 成員的一輪：跑一次 `claude -p`，stdin 開著，做事途中還能把訊息送進去（畫面上的「立刻送」）。

為什麼不是一次把 prompt 寫完就關 stdin：關了之後沒有入口能讓它放下手上的指令。`--input-format stream-json` 的訊息
帶 `priority: "now"`、`uuid`、`origin: {"kind": "human"}` 時，Claude Code（2.1.286 起）會把跑到一半的指令移到背景、當場讀這則；
沒有能移的（正在寫回答）就打斷，接著讀這則。官方文件：Agent SDK 的 SDKUserMessage。
標 human 是因為這個動作只有使用者按按鈕才會發生（核心只收使用者的 /api/send_now）。

什麼時候關 stdin（關了它才會結束）：一輪做完、沒有背景工作在跑，就關。還有背景工作（剛剛被移過去的指令也算）就留著，
這段時間一樣能立刻送；太久沒動靜也關，之後照 Claude Code 自己等背景工作的規則走。
轉送程式被重啟時 stdin 會跟著關：那一輪照樣做完，只是不能再立刻送。
"""
import json
import queue
import threading
import time
import uuid

IDLE_CLOSE = 10          # 一輪做完、沒有背景工作，卻沒關成（例如剛打斷、還有一則要讀）：這麼久沒動靜就關
IDLE_CLOSE_BUSY = 600    # 還有背景工作在跑：最多替它開著這麼久（跟 claude -p 自己等背景 subagent 的上限一樣）


def user_message(text, now=False):
    msg = {"type": "user", "message": {"role": "user", "content": text}, "parent_tool_use_id": None, "uuid": str(uuid.uuid4())}
    if now:
        msg.update(priority="now", origin={"kind": "human"})
    return json.dumps(msg, ensure_ascii=False) + "\n"


class ClaudeRun:
    """proc：已經開好的 claude（stdin、stdout、stderr 都是文字 pipe）。建好就開始寫第一則、讀輸出。"""

    def __init__(self, proc, text):
        self.proc, self.lines, self.err = proc, [], ""
        self.open = True                    # stdin 還開著，送得進去
        self.ended = threading.Event()      # 程式結束了
        self._lock = threading.Lock()       # 寫 stdin 和關 stdin 不能同時
        self._tasks, self._wakeup = 0, 0.0  # 還在跑的背景工作數；它自己排的下一次叫醒（ScheduleWakeup）最晚到什麼時候
        self.result_at = 0.0                # 最近一輪的答案什麼時候出來的
        self._idle = None                   # 上一輪做完的時間；正在做是 None
        self._out = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self._err_reader = threading.Thread(target=self._read_err, daemon=True)
        self._err_reader.start()
        threading.Thread(target=self._write, args=(user_message(text),), daemon=True).start()

    def _write(self, line):
        """寫一則進去；它已經結束或 stdin 關了回 False。"""
        with self._lock:
            if not self.open:
                return False
            try:
                self.proc.stdin.write(line)
                self.proc.stdin.flush()
                return True
            except (OSError, ValueError):
                self.open = False
                return False

    def send_now(self, text):
        return self._write(user_message(text, now=True))

    def close(self):
        with self._lock:
            self.open = False
            try:
                self.proc.stdin.close()
            except (OSError, ValueError):
                pass                        # 它已經結束了

    def _read(self):
        try:
            for line in self.proc.stdout:
                self._out.put((time.time(), line))
        except (OSError, ValueError):
            pass
        self._out.put(None)

    def _read_err(self):
        try:
            self.err = self.proc.stderr.read()
        except (OSError, ValueError):
            pass

    def _note(self, item):
        """看一個事件：記背景工作、這一輪做完了沒。"""
        kind, sub = item.get("type"), item.get("subtype")
        if kind == "system" and sub == "background_tasks_changed":
            self._tasks = len(item.get("tasks") or ())
        elif kind == "assistant":
            self._idle = None
            content = (item.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else ():
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "ScheduleWakeup":
                    given = block.get("input") or {}
                    try:
                        delay = 0 if given.get("stop") else min(3600.0, max(60.0, float(given.get("delaySeconds") or 0)))
                    except (TypeError, ValueError):
                        delay = 3600.0
                    self._wakeup = time.time() + delay + 60 if delay else 0.0
        elif kind == "system" and sub == "init":
            self._idle = None
        elif kind == "result":
            self._idle = time.time()
            # 被立刻送的訊息打斷：那則還要讀，先別關（關了也讀得到，但接下來就不能再立刻送）
            if not self._tasks and self._wakeup < time.time() and not interrupted(item):
                self.close()

    def _tick(self):
        if not self.open or self._idle is None or self._wakeup > time.time():
            return
        if time.time() - self._idle > (IDLE_CLOSE_BUSY if self._tasks else IDLE_CLOSE):
            self.close()

    def results(self):
        """一輪一輪給（每一輪結束的 result 事件），直到程式結束。"""
        try:
            while True:
                try:
                    got = self._out.get(timeout=2)
                except queue.Empty:
                    self._tick()
                    continue
                if got is None:
                    break
                at, line = got
                self.lines.append(line)
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    self._note(item)
                    if item.get("type") == "result":
                        self.result_at = at
                        yield item
        finally:
            self.close()
            self.proc.wait()
            self._err_reader.join(5)
            self.ended.set()


def interrupted(result):
    """這一輪是被後來送進去的訊息打斷的（不是做壞了）：沒有回答，接著會有下一輪。"""
    return str(result.get("terminal_reason") or "").startswith("aborted")


def said(result, known=()):
    """這一輪的答案（一段一段）。2.1.353 起，背景工作接著又跑一輪時，前面幾輪的可能放在 earlier_results（舊的在前）；
    known：前面幾輪已經拿到的，不重複算。"""
    if result.get("is_error"):
        return []
    earlier = result.get("earlier_results")
    earlier = [str(x or "").strip() for x in earlier] if isinstance(earlier, list) else []
    return [t for t in earlier if t and t not in known] + [t for t in [str(result.get("result") or "").strip()] if t]
