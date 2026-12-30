"""房間核心的 HTTP JSON API，只用標準函式庫。

兩個入口：
  本機（ROOMS_PORT，預設 8775）：身分放在 `as`（query 或 JSON body），agent 填自己的 session id、使用者填
    identity.USER。不驗證，只給同一台電腦上的程式用。
  遠端（ROOMS_REMOTE_PORT，預設關閉，auto 自動選埠）：一律要 `Authorization: Bearer <鑰匙>`，身分由鑰匙決定，`as` 不算數。
    給從網路轉進來的請求用（例如 tailscale serve）；轉進來的請求看起來也是 127.0.0.1，所以用另一個埠分開，
    不靠來源位址判斷。鑰匙用 `room key` 在本機發。
"""

import hashlib
import json
import sys
import os
import re
import selectors
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from rooms import i18n, judge, roster, sigauth
from rooms.i18n import tr
from rooms.core import HELPER_PORT, USER, USER_NAME, Core, RoomError

# 遠端的人代表自己時才能用的入口：session 參數必須是它自己（使用者例外）
SELF_ONLY = ("/api/listen", "/api/ack", "/api/touch", "/api/register", "/api/user_here", "/api/delivery")
def _log_rejected(path, token):
    """遠端鑰匙不對時記一行，查「對方送來的是什麼」：只記長度和形狀，不記鑰匙內容。
    形狀：沒帶、「前綴:」開頭（有些平台的憑證保管會先給一個代號，送出前才換成真鑰匙；
    沒換到就會帶著代號送來）、其他。"""
    import re
    import sys
    m = re.match(r"([A-Za-z][A-Za-z0-9_-]{0,15}):", token or "")
    shape = tr("沒帶") if not token else (tr("代號「{0}:」開頭", m.group(1)) if m else tr("一般字串"))
    print(tr("遠端鑰匙不對：{0}，長度 {1}，{2}", path, len(token or ''), shape), file=sys.stderr, flush=True)


NONCES = sigauth.NonceCache()
SigError = sigauth.SigError
SSE_MAX_CONNECTIONS = 16        # 本機、遠端入口分開算
SSE_HEARTBEAT_SECONDS = 10      # 比 Handler 的連線逾時短
SLOW_REQUEST = 2.0              # 處理超過這麼久的請求記進 data/slow.jsonl（核心卡住時看得出是誰）

# 安卓 App 靠的接口版本，每個回應都帶。App 比對後才知道核心是不是太舊（app/…/CoreInfo.java 的 API 是它要的最低版本）。
# App 要用到新的入口、或既有入口改了用法時加一，並在 docs/mobile-app.md「版本相容」補一列。
# 1：/ 的網頁認得 window.roomsAndroid.version；/api/push、/api/push/seen、/api/notifications、/api/download。
# 2：/api/notifications?clipboard=1 另外送 event: clipboard（剪貼簿同步）；沒帶這個參數的舊 App 收不到。
#    （text=1 和 fcm 登記的 text 不升版：舊核心不認得就照舊不帶內容，App 不必擋。）
API_HEADER, API = "X-Rooms-Api", 2

LOCAL_ONLY = ("/api/keys", "/api/pubkeys", "/api/global", "/api/role_title", "/api/role_perms", "/api/windows", "/api/autonames", "/api/accounts", "/api/spawn_queue", "/api/dm/answer", "/api/dm/typed", "/api/letters", "/api/not_now", "/api/clipboard", "/api/notice", "/api/wake_check")   # 發鑰匙、登記公鑰、指定全域角色只在本機做

INDEX_HTML = Path(__file__).parent / "web" / "index.html"
# 網頁殼的靜態檔（不用鑰匙）：分頁圖示（瀏覽器也會自己來要 /favicon.ico，一併給 SVG）、PWA 的 manifest、
# service worker、各尺寸圖示。都是公開的畫面程式，不含任何房間資料。
ICONS = {"/favicon.svg": ("favicon.svg", "image/svg+xml"), "/favicon.ico": ("favicon.svg", "image/svg+xml"),
         "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
         "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json; charset=utf-8"),
         "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
         "/icon-192.png": ("icon-192.png", "image/png"), "/icon-512.png": ("icon-512.png", "image/png"),
         "/icon-maskable-512.png": ("icon-maskable-512.png", "image/png"),
         "/badge-96.png": ("badge-96.png", "image/png")}


def web_index(lang):
    """把獨立頁面當資料放進首頁。APK、瀏覽器和離線快取拿同一份，不另開讀檔入口。"""
    pages = []
    for manifest in sorted((INDEX_HTML.parent / "pages").glob("*/page.json")):
        directory = manifest.parent
        html = directory / "index.html"
        if directory.parent.is_symlink() or directory.is_symlink() or manifest.is_symlink() or html.is_symlink():
            continue
        try:
            info = json.loads(manifest.read_text(encoding="utf-8"))
            if not isinstance(info, dict):
                raise ValueError
            name = info.get("en", info["name"]) if lang == "en" else info["name"]
            if not all(isinstance(s, str) and s.strip() for s in (name, info["icon"])):
                raise ValueError
            pages.append(dict(name=name, icon=info["icon"], html=html.read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError):
            print(f"Skipping invalid page: {directory.name}", file=sys.stderr)
    # 即使頁面內有 </script>，也不能結束外層的 script。
    bundle = json.dumps(pages).replace("<", r"\u003c").encode()
    source = Path(__file__).parent / "friends"
    html = (source / "page.html").read_text(encoding="utf-8").replace(
        "<!--client-->", (source / "client.html").read_text(encoding="utf-8"))
    mailbox = json.dumps(html).replace("<", r"\u003c").encode()
    return i18n.page(INDEX_HTML, lang).replace(b'/*__FRIENDS__*/""', mailbox, 1).replace(b"/*__PAGES__*/[]", bundle, 1).replace(
        b"127.0.0.1:8777", b"127.0.0.1:%d" % HELPER_PORT)       # 小幫手換了埠（ROOMS_LOCAL_PORT），頁面要去那裡找它


def web_build(lang="zh"):
    """畫面檔（網頁、sw.js、manifest、圖示）的內容雜湊。送 sw.js 時換進 __BUILD__：畫面一改，sw.js 的位元組就變，
    瀏覽器才認得有新版，已開著的 App 才能提示「有新版本」。"""
    h = hashlib.sha256()
    for path in sorted({INDEX_HTML, *(INDEX_HTML.parent / n for n, _ in ICONS.values())}):
        if path.exists():
            h.update(path.name.encode() + b"\0" + (web_index(lang) if path == INDEX_HTML else i18n.page(path, lang)))
    return h.hexdigest()[:12]

TASK_ACTIONS = {
    "claim": lambda c, a, t, b: c.claim(a, t),
    "submit": lambda c, a, t, b: c.submit(a, t, b.get("note", "")),
    "close": lambda c, a, t, b: c.close_task(a, t, b.get("result", ""), b.get("note", "")),
    "park": lambda c, a, t, b: c.park_task(a, t, b.get("reason", "")),
    "revise": lambda c, a, t, b: c.revise_task(a, t, b.get("objective", ""), b.get("criteria", ""), b.get("reason", "")),
    "drop": lambda c, a, t, b: c.drop_task(a, t, b.get("reason", "")),
    "amend": lambda c, a, t, b: c.amend_task(a, t, b.get("to", ""), b.get("reason", "")),
}


def make_handler(core, remote=False):
    event_slots = threading.BoundedSemaphore(SSE_MAX_CONNECTIONS)

    class Handler(BaseHTTPRequestHandler):
        # 連線留著重複用：從 Windows 連進 WSL 時每條新連線都要系統配一塊
        # 連續的記憶體當轉接緩衝，記憶體碎了就配不到、請求直接失敗（瀏覽器顯示 Failed to fetch）。
        # 一般回應帶 Content-Length，閒置 30 秒的連線由這邊關掉。
        protocol_version = "HTTP/1.1"
        timeout = 30

        def log_message(self, fmt, *args):  # 安靜；錯誤照樣回給呼叫端
            pass

        def _core_headers(self):
            self.send_header(i18n.HEADER, core.language())
            self.send_header(API_HEADER, str(API))

        def _send(self, status, payload, content_type="application/json; charset=utf-8", *, conditional=False):
            body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if conditional:
                # 視窗狀態與心跳過期都不一定寫檔，以實際回應為準。
                etag = '"' + hashlib.sha256(body).hexdigest() + '"'
                for field in self.headers.get_all("If-None-Match", []):
                    if field.strip() == "*" or any(t.strip().removeprefix("W/") == etag for t in field.split(",")):
                        status = 304
                        break
            self.send_response(status)
            if conditional:
                self.send_header("ETag", etag)
            if self.close_connection:
                self.send_header("Connection", "close")
            # 傳到手機的文字連瀏覽器的快取檔都不能留
            private = self.path.startswith(("/api/handoff", "/api/friends"))
            self.send_header("Cache-Control", "no-store" if private else "private, no-cache" if conditional else "no-cache")
            self._core_headers()
            if status != 304:
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if status != 304:
                self.wfile.write(body)

        def _body(self):
            length = int(self.headers.get("Content-Length") or 0)
            self._raw = self.rfile.read(length) if length else b""      # 簽章認證要用原始本文算雜湊
            if not length:
                return {}
            return json.loads(self._raw.decode("utf-8"))

        def _stream_upload(self, path, room_id, query):
            """驗完身分才讀原始檔案，直接交給核心分塊寫入。"""
            try:
                actor = query.get("as", "")
                if remote:
                    if self.headers.get("X-Rooms-Signature"):
                        raise RoomError(tr("串流上傳不收簽章：簽章須先驗證完整原始本文。使用者請用 Bearer 鑰匙，遠端成員請用 /upload"), 403)
                    actor = self._bearer_actor(path, self._bearer_token(), tr("串流上傳要帶使用者的 Bearer 鑰匙"))
                    if actor != USER:
                        raise RoomError(tr("遠端成員請用 /upload（base64，一次最多 25 MB，更大的分段傳，限檔案類型）"), 403)
                lengths = self.headers.get_all("Content-Length", [])
                if self.headers.get_all("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0].strip()):
                    raise RoomError(tr("串流上傳要帶有效的 Content-Length"))
                return core.save_file_stream(actor, room_id, query.get("name", ""), self.rfile, int(lengths[0]))
            except (RoomError, ValueError, OSError):
                self.close_connection = True          # 本文可能沒讀完，這條連線不能再用
                raise

        def _send_notifications(self, path, query):
            from rooms.notifications import HEARTBEAT_MINUTES, device_name, for_device
            token = self._bearer_token()
            actor = self._bearer_actor(path, token, tr("事件串流要帶 Bearer 鑰匙"))
            if actor != USER:
                raise RoomError(tr("通知只給{0}訂閱", USER_NAME), 403)
            minutes = int(query.get("heartbeat", HEARTBEAT_MINUTES))
            if not 1 <= minutes <= 15:
                raise ValueError("heartbeat: 1-15 min")
            clipboard = query.get("clipboard") == "1"       # 舊 App 看不懂這種事件，要自己說要才送
            text = query.get("text") == "1"                 # 這台手機開了「通知顯示訊息內容」
            feed = core.notifications
            last_id = self.headers.get("Last-Event-ID") or query.get("since", "")
            cursor = feed.start(last_id)
            if not event_slots.acquire(blocking=False):
                raise RoomError(tr("事件串流連線已滿，請稍後重試"), 503)
            self.close_connection = True
            opened = time.monotonic()
            link = feed.connected(device_name(self.headers.get("User-Agent")), minutes, bool(last_id))
            reason = "write failed"
            if clipboard:
                feed.clip_reader(1)
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-transform")
                self.send_header("X-Accel-Buffering", "no")
                self._core_headers()
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(f": connected\nid: {feed.event_id(cursor)}\n\n".encode())
                self.wfile.flush()
                with selectors.DefaultSelector() as incoming:
                    incoming.register(self.connection, selectors.EVENT_READ)
                    remaining = minutes * 60
                    while True:
                        # Check for a closed socket without sending anything to the phone.
                        step = min(10, remaining)
                        before = cursor
                        cursor, events = feed.wait(cursor, step)
                        clip = feed.clip_between(before, cursor) if clipboard else None
                        if incoming.select(timeout=0):
                            reason = "closed by the phone or proxy"
                            return
                        if core.identity_for_key(token) != USER:
                            reason = "key revoked"
                            return
                        remaining -= step
                        if not events and not clip and remaining > 0:
                            continue
                        if not events and not clip:
                            self.wfile.write(b": heartbeat\n\n")
                        batch = [(n, "", for_device(message, text)) for n, message in events]
                        if clip:
                            batch.append((clip[0], "event: clipboard\n", {"text": clip[1]}))
                        for n, kind, message in sorted(batch, key=lambda row: row[0]):      # 編號只往上，手機的進度不倒退
                            data = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
                            self.wfile.write(f"{kind}id: {feed.event_id(n)}\ndata: {data}\n\n".encode("utf-8", "replace"))
                        self.wfile.flush()
                        if clip:
                            feed.log(link, "sent clipboard")
                        if events:
                            feed.log(link, "sent alert " + ",".join(str(n) for n, _ in events))
                        remaining = minutes * 60
            except OSError:
                pass
            finally:
                event_slots.release()
                if clipboard:
                    feed.clip_reader(-1)
                feed.log(link, f"disconnected after {time.monotonic() - opened:.0f}s: {reason}")

        def _send_events(self, path):
            token = self._bearer_token() if remote else None
            if remote:
                self._bearer_actor(path, token, tr("事件串流要帶 Bearer 鑰匙"))
            if not event_slots.acquire(blocking=False):
                raise RoomError(tr("事件串流連線已滿，請稍後重試"), 503)
            self.close_connection = True
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-transform")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("Connection", "close")
                self.end_headers()
                with selectors.DefaultSelector() as incoming:
                    # 這條連線只寫回應；socket 可讀代表對方已關閉或又送了資料。
                    incoming.register(self.connection, selectors.EVENT_READ)
                    revision = None
                    while True:
                        current = core.wait_for_overview_change(revision, SSE_HEARTBEAT_SECONDS)
                        if incoming.select(timeout=0) or (remote and not core.identity_for_key(token)):
                            return
                        self.wfile.write(b"data: update\n\n" if current != revision else b": heartbeat\n\n")
                        self.wfile.flush()
                        revision = current
            except OSError:    # client 離線或讀得太慢（socket timeout）
                pass
            finally:
                event_slots.release()

        def _send_file(self, path, kind, extra=()):
            """一塊一塊送，不整檔進記憶體；收 Range（bytes=a-b、a-、-n），斷了可以從斷的地方接著下載。
            連線的 30 秒逾時是「一次送出要在 30 秒內送完」：對方慢時 1 MB 一塊會超過，大檔送到一半被切斷，
            所以送檔時改成 64 KB 一塊、每塊放寬到 120 秒。"""
            size = path.stat().st_size
            start, end = 0, size - 1
            want = self.headers.get("Range", "")
            m = re.fullmatch(r"\s*bytes=(\d*)-(\d*)\s*", want) if want else None   # 多段、看不懂的照整檔回
            if m and m.group(1) == m.group(2) == "":
                m = None
            if m:
                a, b = m.group(1), m.group(2)
                if a == "":
                    start, end = max(0, size - int(b)), size - 1
                else:
                    start, end = int(a), min(int(b), size - 1) if b else size - 1
                if start >= size or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "private, no-cache")
            for field, value in extra:
                self.send_header(field, value)
            self.end_headers()
            self.connection.settimeout(120)
            left = end - start + 1
            with open(path, "rb") as fh:
                fh.seek(start)
                while left:
                    chunk = fh.read(min(left, 1 << 16))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)

        def _send_download(self, path):
            """票就是授權，不看鑰匙也不看 as：瀏覽器自己下載時帶不了 Authorization 標頭。"""
            token, _, name = path[len("/api/download/"):].partition("/")
            name = unquote(name)
            proof = self.headers.get("If-Range") or self.headers.get("If-Match") or ""   # 後者是安卓系統的下載管理
            file, kind, etag = core.download_open(token, name, proof)
            plain = re.sub(r"[^A-Za-z0-9._ -]", "_", name)        # 只認舊寫法的下載程式用
            self._send_file(file, kind, (
                ("Content-Disposition", f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(name, safe='')}"),
                ("ETag", etag), ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer")))

        def _dispatch(self, method):
            url = urlparse(self.path)
            query = {k: v[-1] for k, v in parse_qs(url.query).items()}
            try:
                if url.path == "/api/friends":
                    if method == "POST":
                        lengths = self.headers.get_all("Content-Length") or []
                        if (len(lengths) != 1 or self.headers.get("Transfer-Encoding") or
                                not re.fullmatch("[0-9]{1,5}", lengths[0]) or not 0 < int(lengths[0]) <= 32768):
                            self.close_connection = True
                            raise RoomError("Invalid request size", 413)
                    if self.headers.get("X-Rooms-Signature") or method not in ("GET", "POST"):
                        self.close_connection = True
                        raise RoomError("Owner bearer required", 403)
                raw = re.fullmatch(r"/api/rooms/([^/]+)/upload_raw", url.path)
                if method == "POST" and raw:
                    return self._send(200, {"ok": True, "result": self._stream_upload(url.path, raw.group(1), query)})
                if method == "GET" and url.path == "/api/notifications":
                    return self._send_notifications(url.path, query)
                if method == "GET" and url.path == "/api/events":
                    return self._send_events(url.path)
                if method == "GET" and url.path.startswith("/api/download/"):
                    return self._send_download(url.path)
                if method == "GET" and url.path.startswith("/api/files/") and url.path != "/api/files/delete":
                    actor = self._remote_actor(url.path, dict(query)) if remote else query.get("as", "")
                    path, kind = core.file_for(actor, unquote(url.path[len("/api/files/"):]))
                    return self._send_file(path, kind)
                body = self._body() if method in ("POST", "PUT") else {}
                if not isinstance(body, dict):
                    raise RoomError("Invalid request")
                args = {**query, **body}
                actor = args.get("as", "")
                if remote and url.path.startswith("/api/"):
                    actor = self._remote_actor(url.path, args)
                started = time.monotonic()
                try:
                    result = self._route(method, url.path, args, actor)
                finally:
                    took = time.monotonic() - started
                    if took >= SLOW_REQUEST and url.path != "/api/listen" and "wait" not in args:   # 長輪詢本來就會等
                        core.slow_note({"what": "request", "method": method, "path": url.path, "actor": str(actor)[:60],
                                        "sec": round(took, 2)})
                if isinstance(result, tuple):
                    self._send(200, result[0], result[1])
                else:
                    self._send(200, {"ok": True, "result": result},
                               conditional=method == "GET" and url.path == "/api/overview")
            except RoomError as error:
                self._send(error.status, {**error.data, "ok": False, "error": str(error)})
            except (ValueError, KeyError) as error:
                self._send(400, {"ok": False, "error": tr("參數不對：{0}", error)})

        def _bearer_token(self):
            header = self.headers.get("Authorization", "")
            return header[7:].strip() if header.lower().startswith("bearer ") else ""

        def _bearer_actor(self, path, token, error):
            actor = core.identity_for_key(token)
            if not actor:
                _log_rejected(path, token)
                raise RoomError(error, 401)
            return actor

        def _remote_actor(self, path, args):
            if self.headers.get("X-Rooms-Signature"):
                try:
                    actor = sigauth.verify(self.headers, self.command, self.path, getattr(self, "_raw", b""),
                                           core.pubkeys_for, NONCES)
                except SigError as error:
                    print(tr("遠端簽章不對：{0}，{1}", path, error), file=sys.stderr, flush=True)
                    raise RoomError(tr("簽章不對"), 401)
            else:
                actor = self._bearer_actor(path, self._bearer_token(),
                                           tr("要鑰匙：Authorization: Bearer <鑰匙>，或簽章標頭（見 rooms/sigauth.py）"))
            if path.startswith(LOCAL_ONLY):
                raise RoomError(tr("這個只能在本機做"), 403)
            if path.startswith(SELF_ONLY) and actor != USER and args.get("session", actor) != actor:
                raise RoomError(tr("只能用你自己的身分"), 403)
            args["as"] = actor
            return actor

        def _via(self, a):
            """這則是從哪裡發的（只用在使用者身分的發言）：房間網頁（瀏覽器同源請求）、room 指令、或其他程式自報的名字。
            只是標示，本機程式要假冒網頁還是做得到；用來讓房裡看得出「不是使用者親手在網頁打的」。"""
            if self.headers.get("Sec-Fetch-Site") == "same-origin":
                return "page"
            given = (self.headers.get("X-Rooms-Via") or str(a.get("via") or "")).strip()
            return " ".join(given.split())[:24] or "program"

        def _sent_from(self):
            """頁面自報是手機還是電腦（每個請求都帶）；只用來讓成員知道使用者人在哪，要不要記由核心看身分決定。"""
            return self.headers.get("X-Rooms-Sent-From") or ""

        @staticmethod
        def _explain_posts(got):
            """遠端成員直接讀事件，文字前面也要有私訊規則與回覆的原文摘要。"""
            from rooms.cli import dm_head_remote, reply_mark
            def explain(e):
                if e["type"] != "post" or not (e.get("dm") or e.get("reply_preview")):
                    return e
                head = dm_head_remote(e) if e.get("dm") else ""
                return dict(e, text=head + reply_mark(e) + e["text"])
            return dict(got, events=[explain(e) for e in got["events"]])

        @staticmethod
        def _quotes(given):
            """發言附的使用者原話。HS 的結果只收本機送來的：遠端那邊沒有這台的 HS，它說查到了沒有根據。"""
            if remote and isinstance(given, list):
                return [{k: v for k, v in q.items() if k != "hs"} if isinstance(q, dict) else q for q in given]
            return given

        def _push(self, method, path, a, actor):
            """Web Push 與安卓 FCM，只給使用者。"""
            if method == "POST" and path == "/api/push/fcm":
                return core.fcm_register(actor, self._bearer_token(), a.get("device"), a.get("token"), a.get("text") is True)
            if method == "POST" and path == "/api/push/seen":       # 手機處理完一則提醒就回報，只留時間和裝置
                if actor != USER:
                    raise RoomError(tr("通知只給{0}訂閱", USER_NAME), 403)
                from rooms.notifications import device_name
                return {"logged": core.notifications.seen(str(a.get("id") or ""),
                                                          device_name(self.headers.get("User-Agent")), a)}
            if method == "GET" and path == "/api/push":
                return core.push_info(actor)
            if method == "POST" and path == "/api/push/subscribe":
                return core.push_subscribe(actor, a.get("subscription"), a.get("label", ""),
                                           a["text"] is True if "text" in a else None)
            if method == "POST" and path == "/api/push/unsubscribe":
                return core.push_unsubscribe(actor, str(a.get("endpoint") or ""), str(a.get("id") or ""))
            if method == "POST" and path == "/api/push/test":
                return core.push_test(actor)
            raise RoomError(tr("沒有這個入口：{0} {1}", method, path), 404)

        def _plan(self, method, path, a, actor):
            """待辦：記事本、看板管理者、看板的卡與列。只傳有帶來的欄位，沒帶的就是不改。"""
            given = lambda *keys: {k: a[k] for k in keys if k in a}
            if "priority" in a:
                raise RoomError(tr("優先序改成房內排名了：卡用 rank（排第幾，1 最優先）＋rank_room（哪間房；卡只在一組時可省），"
                                "列沒有優先序（列的順序就是順序）"))
            if path == "/api/plan":
                if method == "POST":
                    return core.plan_add(actor, a.get("title", ""), a.get("rooms") or (), a.get("status") or "todo",
                                         a.get("rows") or (), a.get("pos"), a.get("deadline", ""))
                return core.plan(actor)
            if path == "/api/plan/deadline-colors" and method == "POST" and "settings" in a:
                return core.set_deadline_colors(actor, a["settings"])
            if path == "/api/plan/notebook":
                if method in ("POST", "PUT"):
                    return core.set_notebook(actor, a.get("text", ""), self._sent_from())
                return core.notebook(actor)
            if path == "/api/plan/start" and method == "POST":
                return core.plan_start(actor, a.get("id", ""), a.get("row"), a.get("room"), a.get("dry") in (True, 1, "1", "true"),
                                       sent_from=self._sent_from())
            if path == "/api/plan/keeper" and method == "POST":
                return core.set_plan_keeper(actor, a.get("kind", ""))
            m = re.fullmatch(r"/api/plan/(P\d+)/approve/undo", path)
            if m and method == "POST":
                return core.plan_approve_undo(actor, m[1], a.get("row"), a.get("seen"))
            m = re.fullmatch(r"/api/plan/(P\d+)/(approve|unapprove)", path)
            if m and method == "POST":
                quote = self._quotes([a["quote"]])[0] if a.get("quote") else None
                return core.plan_approve(actor, m[1], a.get("rows"), quote, m[2] == "approve", a.get("seen"))
            m = re.fullmatch(r"/api/plan/(P\d+)(?:/(delete|rows)(?:/(\d+)(?:/(delete))?)?)?", path)
            if m and method == "POST":
                card, sub, row, row_sub = m.groups()
                if sub is None:
                    return core.plan_set(actor, card, **given("title", "status", "rooms", "pos", "rank", "rank_room", "after", "deadline"))
                if sub == "delete" and row is None:
                    return core.plan_remove(actor, card)
                if sub == "rows" and row is None:
                    return core.plan_row_add(actor, card, given("text", "status", "room", "task", "note", "deadline"))
                if sub == "rows" and row_sub == "delete":
                    return core.plan_row_remove(actor, card, row)
                if sub == "rows":
                    return core.plan_row_set(actor, card, row, given("text", "status", "room", "task", "note", "deadline"))
            raise RoomError(tr("沒有這個入口：{0} {1}", method, path), 404)

        def _route(self, method, path, a, actor):
            if method == "GET" and path in ICONS:
                name, kind = ICONS[path]
                icon = INDEX_HTML.parent / name
                if icon.exists():
                    lang = core.language()
                    if name == "sw.js":
                        return i18n.page(icon, lang).replace(b"__BUILD__", web_build(lang).encode()), kind
                    return i18n.page(icon, lang), kind
            if method == "GET" and path in ("/", "/index.html"):
                if INDEX_HTML.exists():
                    return web_index(core.language()), "text/html; charset=utf-8"
                return b"agent-rooms core", "text/plain; charset=utf-8"
            if method == "POST" and path == "/api/shelve_hint":
                if a.get("keep"):
                    return core.keep_shelve_hint(actor, a["session"])
                return core.judge_shelve(actor, a["session"], a.get("evidence") or {}, a.get("key", ""))
            if method == "POST" and path == "/api/context_alert":
                return core.context_alert(actor, a["session"], a.get("percent", 0), a.get("used"), a.get("window"),
                                          a.get("mode"), a.get("warn"))
            if method == "POST" and path == "/api/worktree_alert":
                return core.worktree_alert(actor, a["session"], a["room_id"], a.get("commits", 0), a.get("files") or [],
                                           a.get("folder", ""), a.get("branch", ""))
            if path == "/api/settings/context":
                if method == "POST":
                    return core.set_context_settings(actor, a.get("settings"))
                return core.context_settings()
            if path == "/api/settings/wake-check":
                if method == "POST":
                    return core.set_wake_settings(actor, a.get("settings"))
                return core.wake_settings()
            if path == "/api/settings/resident-vendor" and method == "POST":
                return core.set_resident_vendor(actor, str(a.get("session") or ""), a.get("vendor"))
            if path == "/api/wake_check":            # 轉送程式：到時間了嗎（GET），送本機看到的狀態來檢查（POST）
                return core.wake_check(a.get("facts") or {}, quota=a.get("quota")) if method == "POST" else core.wake_due()
            if path == "/api/settings/member-layout":
                if method == "POST":
                    return core.set_member_layout(actor, a.get("layout"))
                return core.member_layout()
            if path == "/api/settings/language":
                if method == "POST":
                    return core.set_language(actor, a.get("language"))
                return core.language()
            if method == "POST" and path == "/api/rewind":
                return core.rewind(actor, a["session"], a["room_id"], a.get("seq", 0))
            if path == "/api/clipboard":        # 本機小幫手（rooms/clipwatch.py）；內容只從手機的常駐連線出去，這裡讀不回來
                if method == "POST":
                    return core.clipboard_publish(actor, a.get("text"))
                if method == "GET":
                    return core.clipboard_wanted(actor)
            if path in ("/api/handoff", "/api/handoff/drop"):
                keyed = remote and not self.headers.get("X-Rooms-Signature")      # 用使用者鑰匙登入的頁面才拿得到機密的
                if path == "/api/handoff/drop" and method == "POST":
                    return core.handoff_drop(actor, str(a.get("id", "")), keyed)
                if path == "/api/handoff" and method == "POST":
                    return core.handoff_send(actor, a.get("text"), a.get("secret") in (True, "1", "true", 1))
                if path == "/api/handoff" and method == "GET":
                    return core.handoff_waiting(actor, keyed)
            if path.startswith("/api/push"):
                return self._push(method, path, a, actor)
            if method == "GET" and path == "/api/hosts":
                return core.hosts(actor)
            if method == "GET" and path == "/api/quote":
                return core.verify_quote(actor, a.get("session", ""), a.get("at", ""), a.get("text", ""))
            if (method, path) in (("GET", "/api/friends/list"), ("POST", "/api/friends/send")):
                if not core.friends:
                    raise RoomError(tr("這套核心還沒接上朋友功能，主人可在「個人 → 朋友」貼上邀請連結"), 409)
                from rooms.friends import contact
                if method == "GET":
                    return contact.listing(core.friends, actor)
                return contact.send(core.friends, actor, a.get("to"), a.get("text"))
            if path == "/api/friends":
                if core.identity_for_key(self._bearer_token()) != USER:
                    raise RoomError("Owner bearer required", 403 if self._bearer_token() else 401)
                try:
                    from rooms.friends.service import request
                except ImportError:
                    raise RoomError(tr("這套核心缺少朋友傳訊要用的 cryptography 或 libsodium，裝好後重啟核心"), 424)
                return request(core, method, a)
            if method == "GET" and path == "/api/overview":
                view = core.overview(actor)
                if remote:
                    view["remote"] = True      # 網頁靠它分入口：工具換票只有遠端入口能做
                if core.friends and core.identity_for_key(self._bearer_token()) == USER:
                    view["friend_unread"] = core.friends.unread
                if core.friends and (told := core.friends.told(actor)):
                    view["contact"] = told          # 只給聯絡助手自己：每一輪的提示要用
                return roster.slim(view) if a.get("slim") in ("1", "true") else view      # 網頁要精簡版；沒說的照舊給完整的
            if method == "GET" and path == "/api/offline":
                return core.offline(actor, a.get("room") or None, a["sids"].split(",") if "sids" in a else None)
            if method == "POST" and path == "/api/register":
                return core.register(a["session"], a.get("kind", ""), a.get("name", ""), a.get("spawned_by"),
                                     a.get("platform", ""), a.get("auto_name") in (True, "1", "true", 1))
            if method == "GET" and path == "/api/name_free":
                return core.name_free(a.get("name", ""))
            if method == "POST" and path == "/api/rename":
                return core.rename(actor, a["session"], a["name"])
            if method == "POST" and path == "/api/move":
                return core.move(actor, a["session"], a.get("room_id") or None)
            if method == "GET" and path == "/api/moves":
                return core.moves(actor, a["session"])
            if method == "POST" and path == "/api/role":
                return core.set_role(actor, a["session"], a.get("role", ""))
            if method == "POST" and path == "/api/off":
                return core.set_off(actor, a["session"], a.get("on") in (True, "1", "true", 1), a.get("reason", ""))
            if method == "POST" and path == "/api/shelve":
                return core.shelve(actor, a["session"], a.get("shelved") in (True, "1", "true", 1))
            if method == "POST" and path == "/api/desk":
                return core.desk(actor, a["session"])
            if method == "POST" and path == "/api/pubkeys":
                if a.get("revoke") in (True, "1", "true", 1):
                    return core.revoke_pubkeys(actor, a["identity"])
                return core.add_pubkey(actor, a["identity"], a.get("key", ""), a.get("label", ""))
            if method == "POST" and path == "/api/keys":
                if a.get("revoke") in (True, "1", "true", 1):
                    return core.revoke_keys(actor, a["identity"])
                return core.issue_key(actor, a["identity"], a.get("label", ""))
            if method == "POST" and path == "/api/global":
                return core.set_global(actor, a["session"], a.get("kind", ""), a.get("alias", ""))
            if method == "GET" and path == "/api/perms":
                return core.perms_for(a.get("session", ""))
            if path == "/api/role_perms":
                if method == "POST":
                    return core.set_role_perms(actor, a.get("kind", ""), a.get("perms") or {})
                return core.role_perms()
            if method == "POST" and path == "/api/role_title":
                return core.set_role_title(actor, a.get("kind", ""), a.get("title", ""))
            if method == "GET" and path == "/api/announcements":
                return core.notices(actor)
            if method == "POST" and path == "/api/announcements":
                return core.notice_add(actor, a.get("text"), a.get("until"), a.get("start"))
            if method == "POST" and path == "/api/announcements/remove":
                return core.notice_remove(actor, a.get("id"))
            if method == "GET" and path == "/api/calendar":
                return core.calendar(actor)
            if method == "POST" and path == "/api/calendar":
                return core.calendar_add(actor, a.get("date"), a.get("title"), a.get("time", ""), a.get("note", ""),
                                         a.get("rooms") or ())
            if path.startswith("/api/plan"):
                return self._plan(method, path, a, actor)
            if method == "POST" and path == "/api/calendar/remove":
                return core.calendar_remove(actor, a.get("id"))
            if method == "POST" and path == "/api/user_here":
                return core.user_here(a["session"])
            if method == "POST" and path == "/api/dnd":
                return core.set_dnd(actor, a["session"], a.get("on") in (True, "1", "true", 1))
            if method == "POST" and path == "/api/wait_turn":
                return core.set_wait_turn(actor, a["session"], a.get("on") in (True, "1", "true", 1))
            if method == "GET" and path == "/api/listen":
                flag = lambda k, d: str(a.get(k, d)).lower() in ("1", "true")
                got = core.listen(a["session"], float(a.get("wait", 50)), int(a.get("limit", 200)),
                                   triggers_only=flag("triggers_only", "0"), consume=flag("consume", "1"),
                                   heartbeat=flag("heartbeat", "1"), now_only=flag("now_only", "0"), dm_alone=remote,
                                   letters=not remote and flag("letters", "0"))
                return self._explain_posts(got) if remote else got
            if method == "POST" and path == "/api/send_now":
                return core.send_now(actor, a["session"])
            if method == "POST" and path == "/api/not_now":
                return core.not_now(a["session"], a.get("why"))
            if method == "POST" and path == "/api/ack":
                return core.ack(a["session"], a["room_id"], a["seq"], a.get("turn", ""))
            if method == "POST" and path == "/api/dm":
                return core.open_dm(actor, a["session"])
            if method == "POST" and path == "/api/notice":
                return core.notify_user(actor, str(a.get("text", "")), str(a.get("once", "")))
            if method == "POST" and path == "/api/dm/viewing":
                return core.dm_viewing(actor, a["session"], str(a.get("client", ""))[:64],
                                       a.get("on") in (True, "1", "true", 1), int(a.get("seen") or 0),
                                       n=int(a.get("n") or 0), sent_from=self._sent_from())
            if path == "/api/wake_at":               # 常駐自己排的叫醒
                return core.wake_at(actor, a.get("at"), a.get("note")) if method == "POST" else core.wake_at_list(actor)
            if method == "POST" and path == "/api/wake_at/cancel":
                return core.wake_at_cancel(actor, a.get("id"))
            if method == "GET" and path == "/api/dm/read":
                return core.dm_read(actor, a.get("session", ""), int(a.get("since") or 0), int(a.get("limit") or 50),
                                    int(a["before"]) if a.get("before") else None)
            if method == "POST" and path == "/api/dm/answer":
                got = core.dm_answer(a["session"], a.get("text", ""), a.get("turn", ""), a.get("seqs"), a.get("why", ""),
                                     float(a["ended"]) if a.get("ended") else None, a.get("parts"), a.get("typed"),
                                     final=a.get("final") is not False)
                if got.get("letter") and core.friends:
                    core.friends.answered(**got.pop("letter"))
                return got
            if method == "POST" and path.startswith("/api/letters/"):
                if path == "/api/letters/owner":
                    return core.owner_typed(a["session"])
                if core.letters and path == "/api/letters/take":
                    return core.letters.take(a["session"], a.get("busy") in (True, "1", "true", 1))
                if core.letters and path == "/api/letters/started":
                    return core.letters.started(a["session"], a.get("turn"))
                if core.letters and path == "/api/letters/blocked":
                    return core.letters.why(a["session"], a.get("why"))
            if method == "POST" and path == "/api/dm/typed":
                return core.dm_typed(a["session"], a.get("text", ""), a.get("turn", ""))
            if method == "POST" and path == "/api/accounts":
                return core.set_accounts(a.get("accounts") or {}, a.get("settings"))
            if method == "POST" and path == "/api/autonames":
                return core.set_auto_names(a.get("found") or {})
            if method == "POST" and path == "/api/windows":
                return core.set_windows(a.get("sessions") or (), a.get("windows"), a.get("relayed"), a.get("shells"))
            if method == "POST" and path == "/api/touch":
                return core.touch(a["session"], a.get("gone") in (True, "1", "true", 1))
            if method == "POST" and path == "/api/delivery":
                return core.record_delivery(a["session"], a["action"], a.get("detail", ""),
                                            a.get("light") in (True, "1", "true", 1), a.get("notify") or (),
                                            rooms=a.get("rooms") or ())
            if method == "GET" and path == "/api/deliveries":
                return core.deliveries(int(a.get("limit", 200)))
            if path == "/api/expects_reply" and method == "POST":
                return core.expects_reply(actor, a["room_id"], a["seq"])
            if path == "/api/turns" and method == "POST":
                return core.turn_put(actor, a.get("text", ""), a.get("said_at", ""), a.get("msg_id", ""), a.get("who", "user"),
                                     relay="" if remote else str(a.get("relay") or ""))   # 代送只有本機的轉送程式能說
            if path == "/api/spawn_queue/claim" and method == "POST":
                return core.spawn_claim()
            if path == "/api/spawn_queue/done" and method == "POST":
                return core.spawn_done(a.get("id", ""), a.get("ok") in (True, 1, "1", "true"), a.get("detail", ""),
                                       a.get("session", ""), a.get("account", ""))
            if path == "/api/vault" and method == "POST":
                return core.vault_put(actor, a.get("name", ""), a.get("data", ""))
            if path.startswith("/api/vault"):
                # 保管區只有本機讀得到（使用者、本機的 agent）；遠端的 agent 只能放自己的東西
                if remote:
                    raise RoomError(tr("保管區只能在本機讀"), 403)
                if path == "/api/vault":
                    return core.vault_list(actor, a.get("session", ""))
                parts = unquote(path[len("/api/vault/"):]).split("/", 1)     # 檔名可以帶資料夾
                if len(parts) != 2:
                    raise RoomError(tr("用 /api/vault/<session>/<檔名>"), 404)
                return core.vault_read(actor, parts[0], parts[1], a.get("version", "")), "application/octet-stream"
            if method == "POST" and path == "/api/files/delete":
                return core.delete_file(actor, a.get("rel", ""))
            if method == "POST" and path == "/api/files/ticket":
                if remote and self.headers.get("X-Rooms-Signature"):
                    raise RoomError(tr("請用遠端入口和使用者的 Bearer 鑰匙"), 403)
                return core.download_ticket(actor, str(a.get("rel", "")), self._bearer_token() if remote else "")
            if method == "GET" and path.startswith("/api/files/"):
                return core.read_file(actor, unquote(path[len("/api/files/"):]))
            if method == "POST" and path == "/api/tools/ticket":
                if not remote or self.headers.get("X-Rooms-Signature"):
                    raise RoomError(tr("請用遠端入口和使用者的 Bearer 鑰匙"), 403)
                # 用瀏覽器帶的 Origin 分 http／https 入口：tcp 轉發不加任何標頭，Origin 兩邊都有。
                return core.tool_ticket(self._bearer_token(), str(a.get("id", "")), self.headers.get("Origin", ""))
            if method == "POST" and path == "/api/tools/access":
                if remote or self.headers.get("X-Rooms-Proxy") != "1":
                    raise RoomError(tr("只限本機工具轉送程式"), 403)
                return core.tool_access(str(a["kind"]), str(a["token"]), str(a["id"]), int(a["port"]),
                                        int(a["entry"]))
            if path == "/api/tools":
                if method == "POST":
                    return core.set_tool(actor, a)
                return core.tools(actor)
            if path == "/api/tools/delete" and method == "POST":
                return core.delete_tool(actor, a.get("id", ""))
            if path == "/api/tools/link" and method == "POST":
                return core.link_tool(actor, a.get("id", ""), a.get("room_id", ""),
                                      on=a.get("on", True) not in (False, 0, "0", "false"))
            if path == "/api/rooms":
                if method == "POST":
                    return core.create_room(actor, a.get("name", ""), a.get("owner") or None)
                return core.list_rooms(actor)
            m = re.fullmatch(r"/api/rooms/([RD]\d+)(?:/(\w+))?", path)
            if m:
                room_id, sub = m.groups()
                if sub is None and method == "GET":
                    return core.room(actor, room_id)
                if sub == "pos" and method == "POST":
                    return core.set_room_pos(actor, room_id, a["x"], a["y"])
                if sub == "owner" and method == "POST":
                    return core.set_owner(actor, room_id, a["session"])
                if sub == "host" and method == "POST":
                    return core.host_request(actor, room_id, a.get("quote", ""),
                                             take=a.get("take", True) not in (False, 0, "0", "false"))
                if sub == "spawn" and method == "POST":
                    # 雲端成員附原話申請開成員；准了由本機轉送程式代開（/api/spawn_queue）。代送只有本機的轉送程式能說
                    return core.spawn_request(actor, room_id, a.get("name", ""), a.get("role", ""), a.get("text", ""),
                                              a.get("quote", ""), a.get("account", ""), a.get("model", ""),
                                              a.get("tool_id", ""), relay="" if remote else str(a.get("relay") or ""))
                if sub == "delete" and method == "POST":
                    return core.delete_room(actor, room_id, evict=a.get("evict") in (True, 1, "1", "true"))
                if sub == "hops" and method == "POST":
                    return core.set_hops(actor, room_id, a.get("limit", 0))
                if sub == "hide" and method == "POST":
                    pause = a.get("pause")
                    return core.set_hidden(actor, room_id, a.get("hidden", True) not in (False, 0, "0", "false"),
                                           None if pause in (None, "") else pause not in (False, 0, "0", "false"))
                if sub == "chat" and method == "POST":
                    return core.set_chat(actor, room_id, a.get("on", True) not in (False, 0, "0", "false"))
                if sub == "pause" and method == "POST":
                    return core.set_paused(actor, room_id, a.get("on", True) not in (False, 0, "0", "false"))
                if sub == "gate" and method == "POST":
                    return core.set_gate(actor, room_id, a.get("mode", ""))
                if sub == "resume" and method == "POST":
                    return core.resume(actor, room_id)
                if sub == "name" and method == "POST":
                    return core.rename_room(actor, room_id, a.get("name", ""))
                if sub == "progress" and method == "GET":
                    return core.room_progress(actor, room_id, int(a.get("first", 1)), int(a.get("since", 0)))
                if sub == "history":
                    before = a.get("before")
                    return core.history(actor, room_id, int(a.get("since", 0)), int(a.get("limit", 200)),
                                        int(before) if before not in (None, "") else None)
                if sub == "whiteboard":
                    if method == "PUT" or method == "POST":
                        return core.set_whiteboard(actor, room_id, a.get("text", ""))
                    return core.whiteboard(actor, room_id)
                if sub == "tools":
                    return core.room_tools(actor, room_id)
                if sub == "neighbors":
                    return core.neighbor_boards(actor, room_id)
                if sub == "post" and method == "POST":
                    text = a.get("text", "")
                    core.screen_rights(actor, room_id, text)
                    judged = core.judge_wake(actor, room_id, text) if text.strip() else None
                    return core.post(actor, room_id, text, judged=judged, files=a.get("files"),
                                     in_turn=a.get("in_turn") in (True, "1", "true", 1), via=self._via(a),
                                     quotes=self._quotes(a.get("quotes")), sent_from=self._sent_from(),
                                     reply_to=a.get("reply_to"), stand_in=not remote and a.get("stand_in") is True)   # 代貼只有本機的轉送程式會做
                if sub == "files":
                    return core.room_files(actor, room_id)
                if sub == "upload" and method == "POST":
                    return core.save_file(actor, room_id, a.get("name", ""), a.get("data", ""), a.get("upload") or "",
                                          a.get("offset", 0), a.get("final") in (True, "1", "true", 1))
                if sub == "threads":
                    return core.threads(actor, room_id, open_only=a.get("all") not in ("1", "true", True))
                if sub == "tasks":
                    if method == "POST":
                        return core.create_task(actor, room_id, a.get("objective", ""), a.get("criteria", ""),
                                                a.get("verifier") or None)
                    return core.tasks(actor, room_id)
            m = re.fullmatch(r"/api/threads/(L\d+)/close", path)
            if m and method == "POST":
                return core.close_thread(actor, m.group(1), a.get("note", ""))
            m = re.fullmatch(r"/api/tasks/(T\d+)/(\w+)", path)
            if m and method == "POST" and m.group(2) in TASK_ACTIONS:
                return TASK_ACTIONS[m.group(2)](core, actor, m.group(1), a)
            raise RoomError(tr("沒有這個入口：{0} {1}", method, path), 404)

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        def do_PUT(self):
            self._dispatch("PUT")

    return Handler


class Server(ThreadingHTTPServer):
    # 標準庫只排 5 個：一有新事件，幾十條長輪詢同時回來重連就滿了，多的那幾個要等系統 1 秒、3 秒後重試才連得上
    request_queue_size = 128
    daemon_threads = True


def serve(data_dir, host="127.0.0.1", port=8775, remote_port=0):
    auto = remote_port == "auto"
    remote_port = 0 if auto else int(remote_port or 0)
    core = Core(data_dir)
    judge.on_key_refused = core.judge_key_refused
    core.start_wake_checks()
    if (core.data / "friends" / "config.json").is_file():
        try:
            from rooms.friends.service import start
            start(core)
        except Exception:
            print("Friends disabled: check local configuration, relay binding and libraries", file=sys.stderr, flush=True)
    if auto or remote_port:
        remote = Server((host, remote_port), make_handler(core, remote=True))
        threading.Thread(target=remote.serve_forever, daemon=True).start()
        print(f"agent-rooms remote entry (key required) on http://{host}:{remote.server_port}", flush=True)
    server = Server((host, port), make_handler(core))
    print(f"agent-rooms core on http://{host}:{server.server_port}  data={data_dir}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    serve(os.environ.get("ROOMS_DATA", str(Path(__file__).resolve().parent.parent / "data")),
          os.environ.get("ROOMS_HOST", "127.0.0.1"), int(os.environ.get("ROOMS_PORT", "8775")),
          os.environ.get("ROOMS_REMOTE_PORT", "0"))
