"""電腦和手機之間傳一段文字（room handoff）：只放在核心的記憶體裡，複製一次或 10 分鐘後就消失。

內容不進 state.json、房間紀錄、推播和 log；核心重啟就沒了。頁面從總覽只知道「有幾段在等」（沒有內容），再自己來拿。
機密的只給用使用者鑰匙連進來的頁面（keyed）：本機入口不驗證身分，這台電腦上任何程式都能說自己是使用者。
"""
import secrets
import threading
import time

from rooms.i18n import tr

MINUTES = 10
MAX_BYTES = 60_000       # 手機傳回電腦那條路（轉送程式）一次收 64 KB，兩個方向用同一個上限
MAX_WAITING = 20


def check(text):
    if not isinstance(text, str) or not text.strip():
        raise ValueError(tr("沒有內容可以傳"))
    if len(text.encode("utf-8", "replace")) > MAX_BYTES:
        raise ValueError(tr("太長了：一次最多 {0} KB，長的請用附檔", MAX_BYTES // 1000))


class Handoffs:
    def __init__(self, changed):
        self._changed = changed         # 有新的、或有一段消失時叫一聲，讓各裝置重抓
        self._lock = threading.Lock()
        self._items = {}                # id -> {"text", "secret", "until", "timer"}

    def send(self, text, secret=False):
        check(text)
        with self._lock:
            self._sweep()
            if len(self._items) >= MAX_WAITING:
                raise ValueError(tr("已經有 {0} 段在等，先複製或丟掉幾段", MAX_WAITING))
            key = secrets.token_urlsafe(9)
            timer = threading.Timer(MINUTES * 60, self._expire, (key,))
            timer.daemon = True
            self._items[key] = {"text": text, "secret": bool(secret), "until": time.time() + MINUTES * 60, "timer": timer}
            timer.start()
        self._changed()
        return {"id": key, "secret": bool(secret), "minutes": MINUTES}

    def ids(self):
        with self._lock:
            self._sweep()
            return list(self._items)

    def waiting(self, keyed):
        with self._lock:
            self._sweep()
            now = time.time()
            return [{"id": key, "text": x["text"], "secret": x["secret"], "seconds": max(1, int(x["until"] - now))}
                    for key, x in self._items.items() if keyed or not x["secret"]]

    def drop(self, key, keyed):
        """複製好了、或使用者按了丟掉：每一台的卡片一起消失。已經不在了也算成功（別台先複製走）。"""
        with self._lock:
            item = self._items.get(key)
            if not item or (item["secret"] and not keyed):
                return {"dropped": False}
            self._items.pop(key)["timer"].cancel()
        self._changed()
        return {"dropped": True}

    def _sweep(self):
        # 電腦睡著時計時器會停，醒來先看時鐘；拿著鎖時呼叫
        now = time.time()
        for key in [k for k, x in self._items.items() if x["until"] <= now]:
            self._items.pop(key)["timer"].cancel()

    def _expire(self, key):
        with self._lock:
            self._items.pop(key, None)
        self._changed()
