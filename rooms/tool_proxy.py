"""主機端的工具轉送：手機開本機工具時，用房間發的一次性票換成這個工具的登入，再轉給工具。另跑，絕不公開本機小幫手。"""

import argparse
import http.client
import json
import re
import threading
from contextlib import ExitStack
from http.cookies import SimpleCookie, CookieError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote_plus, urlsplit

from rooms import i18n
from rooms.core import HELPER_ID, HELPER_PORT, TOOL_HTTPS_OFFSET, TOOL_PORT_BASE, TOOL_SESSION_SECONDS
from rooms.i18n import tr
from rooms.i18n import tr

# 不把 cookie、Bearer、代理標頭或只准本機用的指令標頭帶進工具。工具也不能替房間設 cookie 或開 CORS。
REQUEST_HEADERS = ("Accept", "Accept-Language", "Content-Type", "Range", "If-Range")
EXTRA_HEADER = re.compile(r"X-[A-Za-z0-9-]{1,60}")      # 工具自己要的標頭（例如防跨站的自訂標頭），用 --pass-header 加
RESPONSE_HEADERS = ("Content-Type", "Content-Length", "Content-Encoding", "Content-Disposition",
                    "Accept-Ranges", "Content-Range", "X-Content-Type-Options", "Content-Security-Policy",
                    "X-Frame-Options")

HELPER_GET = {"/local/accounts": "force", "/local/keys": "check", "/local/caps": "",
              "/local/window": "session", "/local/doing": "session", "/local/busy": "session", "/local/session": "sid", "/local/badges": "sids",
              "/local/loose": "sids", "/local/tools/map": "id", "/local/tools/status": "",
              "/local/clipboard/sync": ""}
TOOL_ACTIONS = {"/local/tools/start", "/local/tools/stop", "/local/tools/restart"}
HELPER_POST = TOOL_ACTIONS | {"/local/accounts", "/local/accounts/remove", "/local/keys/add",
                              "/local/keys/switch", "/local/keys/replace", "/local/keys/scan", "/local/open",
                              "/local/open_after", "/local/new", "/local/chat", "/local/windows", "/local/folder", "/local/decide",
                              "/local/clipboard", "/local/clipboard/sync"}


def _identifier(value):
    # 對話代號會用作檔名、glob 和命令列引數，不接受路徑、萬用字元或選項。
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.:@+-]{0,199}", value) is not None


def _tool_id(value):
    return isinstance(value, str) and re.fullmatch(r"K[1-9][0-9]{0,4}", value) is not None


def _helper_allowed(method, path):
    if method == "POST":
        return path in HELPER_POST
    base, _, query = path.partition("?")
    if method != "GET" or base not in HELPER_GET:
        return False
    name = HELPER_GET[base]
    if base == "/local/doing":                    # 上次拿到的版本，沒變就不重傳
        query = re.sub(r"&have=[0-9a-f]{1,20}-[0-9a-f]{1,20}$", "", query)
    if not name:
        return not query
    if name in ("check", "force"):
        return query in ("", name + "=0", name + "=1")
    if not query.startswith(name + "=") or "&" in query or "#" in query:
        return False
    value = unquote_plus(query[len(name) + 1:])
    if name == "sids":
        return not value or all(_identifier(s) for s in value.split(","))
    if name == "id":
        return _tool_id(value)
    return _identifier(value)


def _valid_action(path, data):
    if not isinstance(data, dict):
        return False
    if path in TOOL_ACTIONS:
        return set(data) == {"id"} and _tool_id(data["id"])
    if path in ("/local/open", "/local/open_after", "/local/chat"):
        allowed = {"session", "account"} if path == "/local/open" else {"session"}
        account = data.get("account", "")
        return (data.keys() <= allowed and _identifier(data.get("session"))
                and isinstance(account, str) and account.isprintable() and "/" not in account and "\\" not in account)
    if path == "/local/new":
        texts = [data.get("account", ""), data.get("cwd", "")]
        return (data.keys() <= {"kind", "account", "cwd"} and data.get("kind") in ("claude", "codex")
                and all(isinstance(t, str) and len(t) <= 1000 and (not t or t.isprintable()) for t in texts)
                and "/" not in texts[0] and "\\" not in texts[0])
    if path == "/local/clipboard":
        return set(data) == {"text"} and isinstance(data["text"], str) and bool(data["text"].strip())
    if path == "/local/clipboard/sync":
        return set(data) == {"on"} and isinstance(data["on"], bool)
    if path == "/local/windows":
        return (set(data) == {"sessions"} and isinstance(data["sessions"], list)
                and all(_identifier(s) for s in data["sessions"]))
    if path == "/local/folder":
        return (set(data) == {"room_id"} and isinstance(data["room_id"], str)
                and re.fullmatch(r"R[1-9][0-9]{0,38}", data["room_id"]) is not None)
    if path == "/local/decide":
        if not _identifier(data.get("id")) or data.get("choice") not in ("accept", "reject"):
            return False
        fields = {"id", "choice", "source"}
        if data.get("source") == "jl":
            return set(data) == fields
        project = data.get("project")
        return (data.get("source") == "super" and set(data) == fields | {"project"}
                and isinstance(project, str) and bool(project) and project.isprintable())
    return True  # 原來的帳號與 key 由小幫手驗證


def _fields(row, names):
    # 只取畫面用到的純量。尤其 accounts.json 的額外欄位會被小幫手原樣帶出來。
    if not isinstance(row, dict):
        raise ValueError(tr("小幫手格式不符"))
    return {k: row[k] for k in names.split() if k in row and not isinstance(row[k], (dict, list))}


def _strings(items):
    return [s for s in items if isinstance(s, str)] if isinstance(items, list) else []


def _public_account(row):
    out = _fields(row, "name kind home warn running")
    out["running_names"] = _strings(row.get("running_names"))
    usage = row.get("usage") or {}
    view = out["usage"] = _fields(usage, "checked plan")
    for name in ("five_hours", "week"):
        if usage.get(name):
            view[name] = _fields(usage[name], "used mins resets_at")
    if usage.get("error"):
        view["error"] = tr("目前查不到額度")
    if usage.get("stale"):
        view["stale"] = tr("目前顯示上次查到的額度")
    return out


_SECRET = re.compile(
    r"sk-(?:or-|ant-)[A-Za-z0-9_-]+|sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[a-zA-Z0-9_]{20,}"
    r"|github_pat_[A-Za-z0-9_]+|(?<![\w-])[A-Za-z0-9_-]{43}(?![\w-])"
    r"|(?i:\bbearer[ \t]+[^\s\"']+|(?:api[_-]?key|password|token|secret)[\"']?\s*[:=]\s*[\"']?[^\s\"',;]+)")


def _redact(value):
    """工作紀錄、建議與程式圖有自由文字。先遮蔽再編碼 JSON，避免跳脫字元干擾比對。"""
    if isinstance(value, str):
        return _SECRET.sub(tr("[已遮蔽]"), value)
    if isinstance(value, list):
        return [_redact(v) for v in value]
    if isinstance(value, dict):
        return {_redact(k): _redact(v) for k, v in value.items()}
    return value


def _suggestion(row):
    out = _fields(row, "id title kind reason")
    out["subject"] = _fields(row.get("subject") or {}, "memory_entry file session")
    out["evidence"] = [item if isinstance(item, str) else _fields(item, "objective text quote confidence")
                       for item in row.get("evidence") or [] if isinstance(item, (dict, str))]
    return out


def _public_session(data):
    out = _fields(data, "log")
    out["suggestions"] = [_suggestion(row) for row in data.get("suggestions") or []]
    out["super"] = [_fields(row, "id project suggestion reason") for row in data.get("super") or []]
    acc = data.get("acc")
    out["acc"] = None
    if acc:
        view = out["acc"] = _fields(acc, "status objective success_criteria project")
        view["parked"] = [_fields(row, "objective reason") for row in acc.get("parked") or []]
        view["history"] = [_fields(row, "status objective note") for row in acc.get("history") or []]
    return out


def _public_helper(path, data):
    path = path.partition("?")[0]
    if path == "/local/caps":
        out = _fields(data, "acc jl open folder window_batch new")
        accounts = data.get("window_accounts") or {}
        out["window_accounts"] = {k: _strings(accounts.get(k)) for k in ("claude", "codex")}
        return out
    if path == "/local/window":
        return _fields(data, "background pending")
    if path == "/local/busy":
        out = _fields(data, "running")
        if "speech" in data:
            out["speech"] = [_fields(part, "at text") for part in data["speech"]]
        if data.get("now"):
            out["now"] = _fields(data["now"], "name text since ran usual")
        return out
    if path == "/local/doing":
        out = _fields(data, "found running skipped partial rev same")
        out["steps"] = [_fields(row, "kind name text state full since") for row in data.get("steps") or []]
        return out
    if path == "/local/windows":
        return {s: _fields(row, "background pending") for s, row in data.items() if _identifier(s)}
    if path in ("/local/open", "/local/open_after", "/local/new", "/local/folder"):
        return _fields(data, "opened queued background why")
    if path == "/local/chat":
        return _fields(data, "state why")
    if path == "/local/clipboard":
        return _fields(data, "copied why")
    if path == "/local/clipboard/sync":
        return _fields(data, "on why")
    if path == "/local/badges":
        return {s: n for s, n in data.items() if _identifier(s) and type(n) is int}
    if path == "/local/loose":
        return [_suggestion(row) for row in data]
    if path == "/local/session":
        return _public_session(data)
    if path == "/local/decide":
        result = data.get("result") or {}
        out = _fields(result, "id status")
        if result.get("failed") or result.get("status") == "failed":
            out.update(failed=True, error=tr("執行失敗，請在主機確認"))
        return {"ok": data.get("ok") is True, "result": out}
    if path == "/local/tools/status":
        return {tid: up for tid, up in data.items() if _tool_id(tid) and isinstance(up, bool)}
    if path == "/local/tools/map":
        return _fields(data, "id text")
    if path in TOOL_ACTIONS:
        out = _fields(data, "id started already")
        if path == "/local/tools/stop":
            out["stopped"] = True
        return out
    if path.startswith("/local/accounts"):
        return [_public_account(row) for row in data]
    if path == "/local/keys/scan":
        return {"started": data.get("started") is True}
    if path not in ("/local/keys", "/local/keys/add", "/local/keys/switch", "/local/keys/replace"):
        raise ValueError(tr("未知的回應"))
    out = _fields(data, "configured active switched_at checked")
    if not out.get("configured"):
        return {"configured": False}
    out["pending"] = _strings(data.get("pending"))
    out["keys"] = [{**_fields(k, "slot name expires_at limit remaining reset used_week checked_at refused failed"), "tail": str(k.get("tail", ""))[-3:]}
                   for k in data.get("keys", [])]
    out["targets"] = []
    for row in data.get("targets", []):
        target = _fields(row, "id project host path note offline ok")
        target["tails"] = [s[-3:] for s in _strings(row.get("tails"))]
        target["error"] = tr("更新失敗") if row.get("error") else ""
        target["problems"] = [tr("無法確認狀態")] if row.get("problems") else []
        out["targets"].append(target)
    scan = data.get("scan") or {}
    out["scan"] = {**_fields(scan, "at scanned skipped"), "offline": _strings(scan.get("offline")),
                   "outside": [{**_fields(o, "host where"), "tails": [s[-3:] for s in _strings(o.get("tails"))]}
                               for o in scan.get("outside", [])]}
    return out


def make_proxy(origin, tool_id, port, core_port=8775, *, tool_ports=None, pass_headers=(), offset=0):
    """一個 origin 一組埠：這組聽 TOOL_PORT_BASE+offset+編號，只認自己的 origin；核心發的票和登入也綁在這組埠。"""
    room = urlsplit(origin)
    entry = TOOL_PORT_BASE + offset + int(tool_id[1:])
    host = f"{room.hostname}:{entry}"
    tool_origin = f"{room.scheme}://{host}"
    # 瀏覽器的 cookie 不分埠：兩組用不同名字，免得同一台主機上 http 那組的 cookie 蓋掉或混進 https 那組。
    cookie = "rooms_tool_" + tool_id + (f"_{offset}" if offset else "")
    helper = tool_id == HELPER_ID
    allowed_tools = dict(tool_ports or {})

    class Proxy(BaseHTTPRequestHandler):
        timeout = 30
        _sent = False

        def log_message(self, fmt, *args):
            pass

        def _reply(self, status, message="", session="", preflight=False):
            if helper and status >= 400:
                message = json.dumps({"error": message})
            body = message.encode()
            self.send_response(status)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Type", "application/json; charset=utf-8" if helper else "text/plain; charset=utf-8")
            if status != 204:
                self.send_header("Content-Length", str(len(body)))
            if session or (helper and self.headers.get_all("Origin") == [origin]):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Credentials", "true")
            if preflight:
                self.send_header("Access-Control-Allow-Methods", self.headers["Access-Control-Request-Method"])
                self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Rooms-Local")
            if session:
                secure = "; Secure" if room.scheme == "https" else ""
                path = "/local/" if helper else "/"
                self.send_header("Set-Cookie", f"{cookie}={session}; Max-Age={TOOL_SESSION_SECONDS}; "
                                 f"Path={path}; HttpOnly; SameSite=Strict{secure}")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _auth(self, kind, token):
            if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
                return None
            data = json.dumps(dict(kind=kind, token=token, id=tool_id, port=port, entry=entry))
            conn = http.client.HTTPConnection("127.0.0.1", core_port, timeout=5)
            try:
                conn.request("POST", "/api/tools/access", data,
                             {"X-Rooms-Proxy": "1", "Content-Type": "application/json"})
                with conn.getresponse() as response:
                    if response.status != 200:
                        return None
                    return json.load(response)["result"]
            finally:
                conn.close()

        def _serve(self):
            if self.headers.get_all("Host") != [host] or not self.path.startswith("/"):
                return self._reply(403, tr("工具入口不符"))
            lengths = self.headers.get_all("Content-Length", [])
            if ("Transfer-Encoding" in self.headers or len(lengths) > 1
                    or (lengths and not re.fullmatch("[0-9]{1,10}", lengths[0]))):
                return self._reply(400, tr("需要單一的內容長度"))
            length = int(lengths[0]) if lengths else 0
            origins = self.headers.get_all("Origin", [])
            if self.path == "/.rooms-ticket":
                if self.command != "POST" or origins != [origin] or length != 43:
                    return self._reply(403, tr("請從房間開啟"))
                result = self._auth("ticket", self.rfile.read(length).decode("ascii"))
                if not result:
                    return self._reply(403, tr("工具票已失效"))
                return self._reply(204, session=result["session"])

            if helper:
                preflight = self.command == "OPTIONS"
                method = self.headers.get("Access-Control-Request-Method") if preflight else self.command
                if (origins != [origin] or self.requestline.split()[1] != self.path
                        or not _helper_allowed(method, self.path)):
                    return self._reply(403, tr("小幫手不提供此操作"))
                if preflight:
                    return self._reply(204, preflight=True)
                if self.headers.get_all("X-Rooms-Local") != ["1"]:
                    return self._reply(403, tr("缺少小幫手請求標頭"))
            elif origins != [tool_origin] and (origins or self.command not in ("GET", "HEAD")):
                return self._reply(403, tr("只能從工具自己的頁面送出"))
            cookies = SimpleCookie(self.headers.get("Cookie", ""))
            if cookie not in cookies or not self._auth("session", cookies[cookie].value):
                return self._reply(403, tr("工具授權失效，請從房間重新開啟"))
            if helper:
                return self._helper(length)
            self._forward(length)

        def _registered(self, tid):
            expected = allowed_tools.get(tid)
            if not expected:
                return False
            conn = http.client.HTTPConnection("127.0.0.1", core_port, timeout=5)
            try:
                conn.request("GET", "/api/tools")
                with conn.getresponse() as response:
                    if response.status != 200:
                        return False
                    url = f"http://127.0.0.1:{expected}"
                    return any(t["id"] == tid and t.get("url") in (url, url + "/")
                               for t in json.load(response)["result"])
            finally:
                conn.close()

        def _helper(self, length):
            # 不轉送瀏覽器的標頭。只有白名單通過且核心確認 cookie 後才讀本文。
            if length > 65536 or (self.command == "GET" and length):
                return self._reply(400, tr("小幫手請求長度不符"))
            body = self.rfile.read(length) if length else None
            path, _, query = self.path.partition("?")
            if self.command == "POST":
                data = json.loads(body or b"{}")
                if (body and len(body) != length) or not _valid_action(path, data):
                    return self._reply(400, tr("小幫手請求格式不符"))
            headers = {"Origin": "http://127.0.0.1:8775", "X-Rooms-Local": "1", "Content-Type": "application/json"}
            if path in TOOL_ACTIONS or path == "/local/tools/map":
                tid = data["id"] if path in TOOL_ACTIONS else unquote_plus(query[3:])
                if not self._registered(tid):
                    return self._reply(400, tr("工具不在主機轉送清單，或登記的埠不符"))
                headers["X-Rooms-Tool-Port"] = str(allowed_tools[tid])
            if path == "/local/tools/status":
                headers["X-Rooms-Tool-Ports"] = json.dumps(allowed_tools)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=300)
            try:
                conn.request(self.command, self.path, body, headers)
                with conn.getresponse() as response:
                    # 不回送上游的錯誤本文、例外或標頭，避免洩漏憑證或誤重試已送出的寫入。
                    if response.status != 200:
                        if response.status == 400:
                            return self._reply(400, tr("小幫手拒絕操作，請確認參數與主機設定"))
                        return self._reply(502, tr("小幫手無法完成操作"))
                    data = _public_helper(self.path, json.load(response))
                    # 名字、備註和路徑也可能誤貼了 key。
                    return self._reply(200, json.dumps(_redact(data), allow_nan=False))
            except (ValueError, AttributeError, TypeError, RecursionError):
                return self._reply(502, tr("小幫手回應格式不符"))
            finally:
                conn.close()

        def _forward(self, length):
            headers = {h: self.headers[h] for h in REQUEST_HEADERS + tuple(pass_headers) if h in self.headers}
            headers["Host"] = host
            if "Origin" in self.headers:
                headers["Origin"] = tool_origin
            if "Content-Length" in self.headers:
                headers["Content-Length"] = str(length)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
            try:
                conn.request(self.command, self.path, headers=headers)
                while length:
                    chunk = self.rfile.read(min(65536, length))
                    if not chunk:
                        return
                    conn.send(chunk)
                    length -= len(chunk)
                with conn.getresponse() as response:
                    self.send_response(response.status)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Security-Policy", "frame-ancestors " + origin)
                    for name in RESPONSE_HEADERS:
                        if name in response.headers and not (name == "Content-Length" and response.chunked):
                            self.send_header(name, response.headers[name])
                    location = response.headers.get("Location", "")
                    if location.startswith("/") and not location.startswith("//") and "\\" not in location:
                        self.send_header("Location", location)
                    self.end_headers()
                    while chunk := response.read1(65536):
                        self.wfile.write(chunk)
            finally:
                conn.close()

        def _handle(self):
            try:
                self._serve()
            except (CookieError, ValueError, RecursionError):
                self._reply(400, tr("請求格式不符"))
            except (OSError, http.client.HTTPException):
                if not self._sent:
                    self._reply(502, tr("連不到核心或本機工具，請確認兩者都在執行"))

        def end_headers(self):
            self._sent = True
            super().end_headers()

        do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = _handle
        if helper:
            do_OPTIONS = _handle

    return Proxy


def _origin(value):
    """「來源」或「來源=+位移」。核心換票只看頁面是 http 還是 https，所以位移跟著 scheme 走：
    http 是 0，https 是 TOOL_HTTPS_OFFSET（環境變數 ROOMS_TOOL_HTTPS_OFFSET，核心和轉送兩邊要設一樣）。"""
    match = re.fullmatch(r"(https?)://[a-z0-9.-]+(?::[0-9]{1,5})?(?:=\+([0-9]{1,5}))?", value)
    if not match:
        raise argparse.ArgumentTypeError(tr("請指定完整的房間來源，不含路徑或結尾斜線；要寫埠組就寫 來源=+位移"))
    offset = TOOL_HTTPS_OFFSET if match[1] == "https" else 0
    if match[2] and int(match[2]) != offset:
        raise argparse.ArgumentTypeError(tr("{0} 入口的埠組位移是 +{1}（核心換票照這個回埠）；"
                                         "要換位移，核心和轉送都設 ROOMS_TOOL_HTTPS_OFFSET", match[1], offset))
    return value.split("=")[0], offset


def main():
    parser = argparse.ArgumentParser(description=tr(__doc__))
    parser.add_argument("--origin", required=True, action="append", type=_origin, metavar=tr("來源[=+位移]"),
                        help=tr("手機開房間的來源，例如 http://laptop.example:8775；http 和 https 兩個入口各寫一次，"
                             "各自一組埠（https 預設 +%d）") % TOOL_HTTPS_OFFSET)
    parser.add_argument("--core-port", type=int, default=8775, help=tr("主機上核心的本機入口"))
    parser.add_argument("--helper", action="store_true", help=tr("另開 18800（https 那組是 18800+位移），轉送小幫手白名單內的操作"))
    parser.add_argument("--pass-header", action="append", default=[], metavar=tr("X-名稱"),
                        help=tr("另外轉給工具的請求標頭（工具自己要的，例如防跨站的自訂標頭）；可以寫好幾次"))
    parser.add_argument("tools", nargs="*", metavar=tr("K編號=本機埠"))
    args = parser.parse_args()
    i18n.follow(f"http://127.0.0.1:{args.core_port}")
    if not args.tools and not args.helper:
        parser.error(tr("請指定工具或 --helper"))
    if not all(EXTRA_HEADER.fullmatch(h) for h in args.pass_header):
        parser.error(tr("--pass-header 只收 X- 開頭的標頭名稱"))
    tool_ports = {}
    for item in args.tools:
        if not re.fullmatch(r"K[1-9][0-9]{0,4}=[0-9]{1,5}", item):
            parser.error(tr("請指定工具代號與本機埠，例如 K1=8790"))
        tid, port = item.split("=")
        tool_ports[tid] = int(port)
    # 先排好每一組要聽的埠，全部檢查過才開：組與組、工具與房間服務都不能撞埠。
    plan = []
    for origin, offset in args.origin:
        for tid in tool_ports:
            plan.append((TOOL_PORT_BASE + offset + int(tid[1:]), origin, offset, tid))
        if args.helper:
            plan.append((TOOL_PORT_BASE + offset, origin, offset, HELPER_ID))
    listens = [p[0] for p in plan]
    reserved = {args.core_port, 8776, HELPER_PORT, *tool_ports.values()}
    if len({off for _, off in args.origin}) != len(args.origin):
        parser.error(tr("http 和 https 各只能有一個來源（核心換票只分得出這兩種入口）"))
    if len(set(listens)) != len(listens) or any(p > 65535 or p in reserved for p in listens):
        parser.error(tr("工具埠不適用、與房間服務重疊，或兩組來源的埠撞在一起（調 ROOMS_TOOL_HTTPS_OFFSET）"))
    if any(not 1024 <= port <= 65535 for port in tool_ports.values()):
        parser.error(tr("工具埠不適用或與房間服務重疊"))
    with ExitStack() as stack:
        servers = []
        for listen, origin, offset, tid in plan:
            if tid == HELPER_ID:
                handler = make_proxy(origin, HELPER_ID, HELPER_PORT, args.core_port, tool_ports=tool_ports, offset=offset)
            else:
                handler = make_proxy(origin, tid, tool_ports[tid], args.core_port, pass_headers=args.pass_header,
                                     offset=offset)
            servers.append(stack.enter_context(ThreadingHTTPServer(("127.0.0.1", listen), handler)))
        for server in servers:
            threading.Thread(target=server.serve_forever, daemon=True).start()
        threading.Event().wait()


if __name__ == "__main__":
    main()
