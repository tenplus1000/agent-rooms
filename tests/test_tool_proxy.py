"""遠端核心發票、主機向本機核心換票、瀏覽器載入不同埠的工具。全用暫存資料和系統分配的埠。"""

import contextlib
import http.client
import io
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from rooms.core import Core, USER, TOOL_SESSION_SECONDS
from rooms.server import make_handler
from rooms.tool_proxy import HELPER_GET, HELPER_POST, _public_helper, make_proxy

ROOM = "http://laptop.test:8775"
HOST = "laptop.test:18801"


class ExampleTool(BaseHTTPRequestHandler):
    def do_GET(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.calls.append((self.path, self.headers, body))
        result = {"/": b'<script src="/static/charts.js"></script>', "/static/charts.js": b'fetch("/api/data")',
                  "/api/data": b'[123]'}.get(self.path, body)
        self.send_response(200)
        self.send_header("Content-Length", str(len(result)))
        self.send_header("Set-Cookie", "untrusted=1")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(result)

    do_POST = do_PUT = do_GET

    def log_message(self, *args):
        pass


class ToolProxyTest(unittest.TestCase):
    def serve(self, handler):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.core = Core(tmp.name)
        self.key = self.core.issue_key(USER, USER)["key"]
        self.tool = self.serve(ExampleTool)
        self.tool.calls = []
        for name in ("一", "二"):
            self.core.set_tool(USER, dict(name=name, category="dashboard",
                                          url=f"http://127.0.0.1:{self.tool.server_port}/"))
        self.remote = self.serve(make_handler(self.core, remote=True))
        self.local = self.serve(make_handler(self.core))
        self.proxy = self.serve(make_proxy(ROOM, "K1", self.tool.server_port, self.local.server_port,
                                           pass_headers=("X-Tool-Guard",)))

    def request(self, server, path, body=None, headers=None, method=None):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        try:
            conn.request(method or ("POST" if body is not None else "GET"), path, body,
                         {"Host": HOST, **(headers or {})})
            with conn.getresponse() as r:
                return r.status, r.headers, r.read()
        finally:
            conn.close()

    def ticket(self):
        status, _, body = self.request(self.remote, "/api/tools/ticket", '{"id":"K1"}',
                                       {"Authorization": "Bearer " + self.key})
        self.assertEqual(status, 200)
        result = json.loads(body)["result"]
        self.assertEqual(result["port"], 18801)
        return result["ticket"]

    def exchange(self, token, origin=ROOM):
        return self.request(self.proxy, "/.rooms-ticket", token, {"Origin": origin})

    def login(self):
        ticket = self.ticket()
        status, headers, _ = self.exchange(ticket)
        self.assertEqual(status, 204)
        self.assertEqual(headers["Access-Control-Allow-Origin"], ROOM)
        self.assertEqual(headers["Access-Control-Allow-Credentials"], "true")
        cookie = headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertNotIn(self.key, cookie)
        self.assertNotIn(ticket, cookie)
        self.assertEqual(self.exchange(ticket)[0], 403)
        return {"Cookie": cookie.split(";")[0]}

    def test_only_user_bearer_and_no_remote_redemption(self):
        self.core.register("member", "codex", "成員")
        member = self.core.issue_key(USER, "member")["key"]
        for server, token, expected in ((self.remote, "", 401), (self.remote, member, 403),
                                        (self.local, self.key, 403)):
            status, _, _ = self.request(server, "/api/tools/ticket", json.dumps({"id": "K1", "as": USER}),
                                        {"Authorization": "Bearer " + token})
            self.assertEqual(status, expected)
        self.assertEqual(self.request(self.remote, "/api/tools/access", "{}",
                                     {"Authorization": "Bearer " + self.key, "X-Rooms-Proxy": "1"})[0], 403)
        self.assertEqual(self.request(self.local, "/api/tools/access", "{}")[0], 403)

    def test_invalid_expired_or_misdirected(self):
        token = self.ticket()
        self.assertEqual(self.exchange("x" * 43)[0], 403)
        self.assertEqual(self.exchange(token, "http://other.test")[0], 403)
        other = self.core.tool_ticket(self.key, "K2")["ticket"]
        self.assertEqual(self.exchange(other)[0], 403)
        self.assertEqual(self.request(self.proxy, "/api/data")[0], 403)
        with patch("rooms.core.time.monotonic", return_value=time.monotonic() + 61):
            self.assertEqual(self.exchange(token)[0], 403)
        self.assertFalse(self.tool.calls)

    def test_revocation_invalidates_session_and_outstanding_ticket(self):
        headers = self.login()
        token = self.ticket()
        self.core.revoke_keys(USER, USER)
        self.core.issue_key(USER, USER)
        self.assertEqual(self.exchange(token)[0], 403)
        self.assertEqual(self.request(self.proxy, "/api/data", headers=headers)[0], 403)
        self.assertFalse(self.tool.calls)

    def test_https_and_tool_isolation(self):
        room = "https://laptop.test"
        proxy = self.serve(make_proxy(room, "K2", self.tool.server_port, self.local.server_port))
        token = self.core.tool_ticket(self.key, "K2")["ticket"]
        host = "laptop.test:18802"
        status, headers, _ = self.request(proxy, "/.rooms-ticket", token, {"Host": host, "Origin": room})
        self.assertEqual(status, 204)
        self.assertIn("; Secure", headers["Set-Cookie"])
        cookie = headers["Set-Cookie"].split(";")[0]
        self.assertEqual(self.request(proxy, "/", headers={"Host": host, "Cookie": cookie})[0], 200)
        self.assertEqual(self.request(proxy, "/", headers={"Cookie": cookie})[0], 403)
        forged = cookie.replace("rooms_tool_K2=", "rooms_tool_K1=")
        self.assertEqual(self.request(self.proxy, "/", headers={"Cookie": forged})[0], 403)

    def test_session_expiry_and_changed_registration(self):
        headers = self.login()
        with patch("rooms.core.time.monotonic", return_value=time.monotonic() + TOOL_SESSION_SECONDS + 1):
            self.assertEqual(self.request(self.proxy, "/", headers=headers)[0], 403)
        self.core.set_tool(USER, dict(id="K1", url="http://127.0.0.1:8775/"))
        self.assertEqual(self.request(self.proxy, "/", headers=headers)[0], 403)
        self.assertEqual(self.exchange(self.ticket())[0], 403)
        self.assertFalse(self.tool.calls)

    def test_absolute_resources_and_authenticated_writes(self):
        headers = self.login()
        for path, expected in (("/", b'"/static/charts.js"'), ("/static/charts.js", b'"/api/data"'),
                               ("/api/data", b"[123]")):
            status, response, data = self.request(self.proxy, path, headers=headers)
            self.assertEqual(status, 200)
            self.assertIn(expected, data)
            self.assertNotIn("Set-Cookie", response)
            self.assertNotIn("Access-Control-Allow-Origin", response)
        for origin in ("", ROOM, "http://laptop.test:18802"):
            self.assertEqual(self.request(self.proxy, "/save", b"abc", {**headers, "Origin": origin})[0], 403)
        self.assertEqual(len(self.tool.calls), 3)
        headers.update({"Origin": "http://" + HOST, "Authorization": "Bearer secret",
                        "X-HFL-Run": "1", "X-Tool-Guard": "1", "Content-Type": "application/octet-stream"})
        self.assertEqual(self.request(self.proxy, "/save?a=1", b"abc", headers, "PUT")[2], b"abc")
        path, sent, body = self.tool.calls[-1]
        self.assertEqual((path, sent["Host"], sent["Origin"], body), ("/save?a=1", HOST, "http://" + HOST, b"abc"))
        self.assertEqual(sent["X-Tool-Guard"], "1")        # 啟動時用 --pass-header 加的才轉；沒加的（X-HFL-Run）照樣擋
        for name in ("Cookie", "Authorization", "X-HFL-Run"):
            self.assertNotIn(name, sent)

    def helper(self):
        from rooms import local
        upstream = self.serve(local.Handler)
        self.mock("rooms.core.HELPER_PORT", upstream.server_port)
        self.mock("rooms.local.ORIGINS", {"http://127.0.0.1:8775"})
        self.bridge = self.serve(make_proxy(ROOM, "K0", upstream.server_port, self.local.server_port,
                                            tool_ports={"K1": self.tool.server_port}))
        self.mock("rooms.local.CORE", f"http://127.0.0.1:{self.local.server_port}")
        self.room_headers = {"Host": "laptop.test:18800", "Origin": ROOM, "X-Rooms-Local": "1",
                             "Content-Type": "application/json"}

    def mock(self, name, *args, **kwargs):
        replacement = patch(name, *args, **kwargs)
        self.addCleanup(replacement.stop)
        return replacement.start()

    def helper_ticket(self):
        status, _, body = self.request(self.remote, "/api/tools/ticket", '{"id":"K0"}',
                                       {"Authorization": "Bearer " + self.key})
        self.assertEqual(status, 200)
        result = json.loads(body)["result"]
        self.assertEqual(result["port"], 18800)
        return result["ticket"]

    def helper_login(self):
        token = self.helper_ticket()
        status, headers, _ = self.request(self.bridge, "/.rooms-ticket", token,
                                          {"Host": "laptop.test:18800", "Origin": ROOM})
        self.assertEqual(status, 204)
        self.assertIn("Path=/local/;", headers["Set-Cookie"])
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.room_headers["Cookie"] = headers["Set-Cookie"].split(";")[0]

    def test_helper_authentication(self):
        self.helper()
        self.core.register("member", "codex", "成員")
        member = self.core.issue_key(USER, "member")["key"]
        self.assertEqual(self.request(self.remote, "/api/tools/ticket", '{"id":"K0"}',
                                      {"Authorization": "Bearer " + member})[0], 403)
        read = self.mock("rooms.local.accounts_view", return_value=[])
        get = lambda: self.request(self.bridge, "/local/accounts", headers=self.room_headers)
        self.assertEqual(get()[0], 403)
        token = self.helper_ticket()
        with patch("rooms.core.time.monotonic", return_value=time.monotonic() + 61):
            self.assertEqual(self.request(self.bridge, "/.rooms-ticket", token, self.room_headers)[0], 403)
        self.assertEqual(self.request(self.bridge, "/.rooms-ticket", self.ticket(), self.room_headers)[0], 403)
        self.helper_login()
        self.assertEqual(get()[0], 200)
        with patch("rooms.core.time.monotonic", return_value=time.monotonic() + TOOL_SESSION_SECONDS + 1):
            self.assertEqual(get()[0], 403)
        self.core.revoke_keys(USER, USER)
        status, headers, _ = get()
        self.assertEqual(status, 403)
        self.assertEqual(headers["Access-Control-Allow-Origin"], ROOM)
        read.assert_called_once_with(False)

    def test_helper_cors_and_whitelist(self):
        self.helper()
        opts = {**self.room_headers, "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,x-rooms-local"}
        status, headers, _ = self.request(self.bridge, "/local/keys/add", headers=opts, method="OPTIONS")
        self.assertEqual(status, 204)
        self.assertEqual(headers["Access-Control-Allow-Credentials"], "true")
        self.assertIn("X-Rooms-Local", headers["Access-Control-Allow-Headers"])
        self.assertEqual(self.request(self.bridge, "/local/folder", headers=opts, method="OPTIONS")[0], 204)
        self.assertEqual(self.request(self.bridge, "/local/unknown", headers=opts, method="OPTIONS")[0], 403)
        self.helper_login()
        with patch("rooms.local.Handler.do_POST") as post, patch("rooms.local.Handler.do_GET") as get:
            for path in ("open/", "open?session=a", "folder/extra", "decide?choice=accept", "window", "session",
                         "tools/stop/", "tools/%73tart", "tools/restart?x", "tools/status?id=K1", "caps?x", "loose",
                         "keys/add/extra", "accounts;anything", "keys/../open", "%6beys", "accounts?other=1"):
                for method in ("GET", "POST"):
                    self.assertEqual(self.request(self.bridge, "/local/" + path, headers=self.room_headers,
                                                  method=method)[0], 403, (method, path))
            for method, path in (("GET", "keys/add"), ("GET", "accounts/remove"), ("PUT", "accounts"),
                                 ("POST", "keys"), ("DELETE", "keys/switch"), ("POST", "accounts?force=1"),
                                 ("GET", "open"), ("GET", "tools/start"), ("POST", "tools/map"), ("POST", "caps")):
                self.assertEqual(self.request(self.bridge, "/local/" + path, headers=self.room_headers,
                                              method=method)[0], 403)
            for change in ({"Origin": "http://" + HOST}, {"Origin": ""}, {"Host": HOST}, {"X-Rooms-Local": ""}):
                self.assertEqual(self.request(self.bridge, "/local/accounts",
                                              headers={**self.room_headers, **change})[0], 403)
            post.assert_not_called()
            get.assert_not_called()

    def test_helper_key_management_never_echoes_secrets(self):
        self.helper()
        self.helper_login()
        secret = "sk-or-v1-" + "a" * 61 + "987"
        result = {"configured": True, "active": "1", "keys": [
            {"slot": "1", "name": "A", "tail": secret, "key": secret, "private": "forbidden",
             "remaining": 7.5, "expires_at": "2030-01-01T00:00:00Z"}],
            "targets": [{"id": "example", "note": "備註 " + secret, "tails": [secret],
                         "problems": ["forbidden"], "error": secret}],
            "scan": {"procs": {"forbidden": secret}, "outside": [{"where": secret, "tails": [secret]}]}}
        view = self.mock("rooms.keyswitch.view", return_value=result)
        add = self.mock("rooms.keyswitch.add", return_value=result)
        switch = self.mock("rooms.keyswitch.switch", return_value=result)
        replace = self.mock("rooms.keyswitch.replace", return_value=result)
        scanned = threading.Event()
        self.mock("rooms.keyswitch.scan", side_effect=scanned.set)
        for path, body in (("keys?check=1", None), ("keys/add", json.dumps({"name": "A", "key": secret})),
                           ("keys/switch", '{"slot":"1"}'),
                           ("keys/replace", json.dumps({"slot": "1", "key": secret})), ("keys/scan", "{}")):
            status, headers, data = self.request(self.bridge, "/local/" + path, body, self.room_headers)
            self.assertEqual(status, 200)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertNotIn(secret, data.decode() + str(headers))
            self.assertNotIn("forbidden", data.decode())
            response = json.loads(data)
            if path == "keys/scan":
                self.assertTrue(response["started"])
            else:
                self.assertEqual(response["keys"], [{"name": "A", "slot": "1", "tail": "987", "remaining": 7.5,
                                                      "expires_at": "2030-01-01T00:00:00Z"}])
                self.assertEqual(response["targets"][0]["tails"], ["987"])
        view.assert_called_once_with(True)
        add.assert_called_once_with("A", secret)
        switch.assert_called_once_with("1")
        replace.assert_called_once_with("1", secret)
        self.assertTrue(scanned.wait(2))
        for error, expected in ((ValueError(secret), 400), (RuntimeError(secret), 502)):
            add.side_effect = error
            status, _, data = self.request(self.bridge, "/local/keys/add", json.dumps({"key": secret}), self.room_headers)
            self.assertEqual(status, expected)
            self.assertNotIn(secret, json.loads(data)["error"])

    def test_helper_accounts_and_usage(self):
        self.helper()
        self.helper_login()
        account = {"name": "test", "kind": "codex", "home": "/tmp/test", "warn": "80"}
        row = {**account, "token": "private", "running_names": ["測試"], "running": 1,
               "usage": {"five_hours": {"used": 12, "private": "private"}, "stale": "private", "api_key": "private"}}
        view = self.mock("rooms.local.accounts_view", return_value=[row])
        add = self.mock("rooms.quota.upsert")
        remove = self.mock("rooms.quota.remove")
        for path, body in (("accounts?force=1", None), ("accounts", json.dumps(account)),
                           ("accounts/remove", '{"name":"test"}')):
            status, _, data = self.request(self.bridge, "/local/" + path, body, self.room_headers)
            self.assertEqual(status, 200)
            self.assertNotIn(b"private", data)
            self.assertEqual(json.loads(data)[0]["usage"]["five_hours"]["used"], 12)
        view.assert_any_call(True)
        add.assert_called_once_with(account)
        remove.assert_called_once_with("test")

    def action(self, path, payload=None, expected=200):
        body = None if payload is None else json.dumps(payload)
        status, headers, data = self.request(self.bridge, "/local/" + path, body, self.room_headers)
        self.assertEqual(status, expected, (path, data[:150]))
        self.assertEqual(headers["Access-Control-Allow-Origin"], ROOM)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn(b"private", data)
        return json.loads(data)

    def test_helper_windows_and_folder(self):
        self.helper()
        self.helper_login()
        self.mock("rooms.local.caps", return_value={"acc": True, "open": True, "window_batch": True,
                  "window_accounts": {"codex": ["work"], "secret": "private"}, "token": "private"})
        self.assertEqual(self.action("caps?")["window_accounts"]["codex"], ["work"])
        state = {"background": True, "pending": False, "token": "private"}
        self.mock("rooms.local.window_state", return_value=state)
        batch = self.mock("rooms.local.window_states", return_value={"a1": state})
        self.assertEqual(self.action("window?session=a1"), {"background": True, "pending": False})
        self.assertTrue(self.action("windows", {"sessions": ["a1", "a2"]})["a1"]["background"])
        batch.assert_called_once_with(["a1", "a2"])
        opened = {"opened": True, "cwd": "private", "path": "private"}
        launch = self.mock("rooms.local.open_window", return_value=opened)
        self.assertTrue(self.action("open", {"session": "a1", "account": "work"})["opened"])
        launch.assert_called_once_with("a1", "work")
        self.assertTrue(self.action("open", {"session": "a2"})["opened"])
        after = self.mock("rooms.local.open_after", return_value={"queued": True})
        self.assertTrue(self.action("open_after", {"session": "a2"})["queued"])
        after.assert_called_once_with("a2")
        new = self.mock("rooms.local.new_conversation", return_value={**opened, "why": None})
        self.assertEqual(self.action("new", {"kind": "codex", "account": "work", "cwd": "~/專案"}), {"opened": True, "why": None})
        new.assert_called_once_with("codex", "work", "~/專案")
        for bad in ({"kind": "bash"}, {}, {"kind": "claude", "account": "/etc"}, {"kind": "claude", "cwd": "/a\nb"},
                    {"kind": "claude", "cwd": 1}, {"kind": "claude", "home": "/x"}):
            self.action("new", bad, 400)
        new.assert_called_once()
        folder = self.mock("rooms.local.open_folder", return_value=opened)
        self.assertEqual(self.action("folder", {"room_id": "R10"}), {"opened": True})
        folder.assert_called_once_with("R10")
        self.core.revoke_keys(USER, USER)
        self.action("folder", {"room_id": "R10"}, 403)
        folder.assert_called_once()

    def test_helper_chat_reply_reaches_the_phone(self):
        self.helper()
        self.helper_login()
        replies = {"open": {"state": "open"}, "queued": {"state": "queued"},
                   "failed": {"state": "failed", "why": "這台電腦找不到這個對話", "path": "private"}}
        chat = self.mock("rooms.local.open_chat", side_effect=lambda session: replies[session])
        self.assertEqual(self.action("chat", {"session": "open"}), {"state": "open"})
        self.assertEqual(self.action("chat", {"session": "queued"}), {"state": "queued"})
        self.assertEqual(self.action("chat", {"session": "failed"}), {"state": "failed", "why": "這台電腦找不到這個對話"})
        self.assertEqual(chat.call_count, 3)

    def test_helper_clipboard_from_the_phone(self):
        """手機傳來的字原樣交給剪貼簿；轉送程式和小幫手的回應、錯誤和印出來的東西都沒有那段字。"""
        self.helper()
        text = 'k3y-楓葉 "$x`\n第二行'
        self.action("clipboard", {"text": text}, 403)                      # 還沒用使用者鑰匙換票
        self.helper_login()
        with patch("rooms.clipboard.write", return_value={"copied": True, "text": text}) as write, \
                contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(self.action("clipboard", {"text": text}), {"copied": True})
            write.assert_called_once_with(text)
            write.return_value = {"copied": False, "why": "要裝 xclip"}
            self.assertEqual(self.action("clipboard", {"text": text}), {"copied": False, "why": "要裝 xclip"})
            write.side_effect = RuntimeError(text)
            self.assertNotIn("k3y", json.dumps(self.action("clipboard", {"text": text}, 502), ensure_ascii=False))
            for bad in ({}, {"text": ""}, {"text": 1}, {"text": text, "path": "/tmp/x"}):
                self.action("clipboard", bad, 400)
            self.assertEqual(write.call_count, 3)
        self.assertNotIn("k3y", err.getvalue() + out.getvalue())

    def test_every_helper_path_has_a_public_view(self):
        """放行的路徑都要有對應的回應整理：漏了的話，小幫手照做了，手機卻看到「小幫手回應格式不符」。"""
        for path in sorted(set(HELPER_GET) | HELPER_POST):
            data = [] if path.startswith(("/local/accounts", "/local/loose")) else {}
            with self.subTest(path=path):
                _public_helper(path, data)

    def test_helper_suggestions_and_decisions(self):
        self.helper()
        self.helper_login()
        badges = self.mock("rooms.local.badges", return_value={"a1": 1, "key": "private"})
        self.assertEqual(self.action("badges?sids=a1%2Ca2"), {"a1": 1})
        badges.assert_called_once_with(["a1", "a2"])
        suggestion = {"id": "s1", "title": "test", "subject": {"session": "a1", "auth": "private"},
                      "evidence": ["Bearer private", {"objective": "test", "key": "private"}]}
        loose = self.mock("rooms.local.loose", return_value=[suggestion])
        self.assertEqual(self.action("loose?sids=")[0]["subject"], {"session": "a1"})
        loose.assert_called_once_with([])
        self.mock("rooms.local.session_view", return_value={
            "log": "API_KEY=private\n" + self.key, "acc": {"status": "active", "objective": "check",
            "history": [{"status": "failed", "token": "private"}], "parked": [{"objective": "task"}]},
            "suggestions": [suggestion], "super": [{"id": "s2", "suggestion": "new", "project": "/p"}]})
        view = self.action("session?sid=a1")
        self.assertNotIn(self.key, view["log"])
        self.assertEqual(view["acc"]["history"], [{"status": "failed"}])
        self.assertEqual(view["suggestions"][0]["evidence"][1], {"objective": "test"})
        decide = self.mock("rooms.local.decide", return_value={"status": "accepted", "raw": "private"})
        for choice in ({"id": "s1", "source": "jl", "choice": "accept"},
                       {"id": "s2", "source": "super", "choice": "reject", "project": "/p"}):
            self.assertEqual(self.action("decide", choice)["result"]["status"], "accepted")
            decide.assert_called_with(choice)
        decide.return_value = {"failed": {"error": "private"}}
        self.assertTrue(self.action("decide", choice)["result"]["failed"])

    def test_helper_tool_ports_and_lifecycle(self):
        self.helper()
        self.helper_login()
        info = {"id": "K1", "log": "private", "path": "private", "text": "sk-or-v1-private", "started": True}
        self.mock("rooms.local._alive", return_value=True)
        self.assertEqual(self.action("tools/status"), {"K1": True})
        for op in ("start", "stop", "restart", "map"):
            path = "tools/" + op
            fn = self.mock("rooms.local." + ("tool_map" if op == "map" else op + "_tool"), return_value=info)
            def call(tid, expected):
                if op == "map":
                    return self.action(path + "?id=" + tid, expected=expected)
                return self.action(path, {"id": tid}, expected)
            result = call("K1", 200)
            self.assertEqual(result["id"], "K1")
            call("K2", 400)   # 核心有登記同埠，但主機沒有配置 K2
            self.core.set_tool(USER, dict(id="K1", url="http://127.0.0.1:8775/"))
            call("K1", 400)
            fn.assert_called_once_with("K1", str(self.tool.server_port))
            self.core.set_tool(USER, dict(id="K1", url=f"http://127.0.0.1:{self.tool.server_port}/"))

    def test_helper_port_changed_after_proxy_check(self):
        self.helper()
        self.helper_login()
        self.mock("rooms.local.core_tools", return_value=[{"id": "K1", "url": "http://127.0.0.1:8775/",
                                                          "repo": "private", "start": "private"}])
        listeners = self.mock("rooms.local._listeners", return_value=[])
        alive = self.mock("rooms.local._alive", return_value=True)
        write = self.mock("rooms.codemap.write")
        for op in ("start", "stop", "restart"):
            self.action("tools/" + op, {"id": "K1"}, 400)
        self.action("tools/map?id=K1", expected=400)
        self.assertEqual(self.action("tools/status"), {})
        listeners.assert_not_called()
        alive.assert_not_called()
        write.assert_not_called()

    def test_helper_rejects_bad_arguments_before_calling_host(self):
        self.helper()
        self.helper_login()
        with patch("rooms.local.Handler.do_POST") as post, patch("rooms.local.Handler.do_GET") as get:
            for path in ("window?session=*", "window?session=a&session=b", "session?sid=..%2Fetc",
                         "session?sid=--help", "badges?sids=a,%2A", "tools/map?id=K0", "tools/map?id=K1&repo=x"):
                self.action(path, expected=403)
            for path, data in (("open", {"session": "../a"}), ("open_after", {"session": "*"}),
                               ("windows", {"sessions": [None]}), ("open", {"session": "x", "account": "/tmp"}),
                               ("folder", {"room_id": "R1/.."}), ("tools/start", {"id": "K1", "start": "bad"}),
                               ("tools/stop", {"id": "K0"}), ("tools/restart", {"id": ["K1"]}),
                               ("decide", {"id": "s1", "choice": "accept", "source": "other"}),
                               ("decide", {"id": "--help", "choice": "accept", "source": "jl"}),
                               ("decide", {"id": "a", "source": "super", "choice": "accept"})):
                self.action(path, data, 400)
            post.assert_not_called()
            get.assert_not_called()


class TwoEntriesTest(unittest.TestCase):
    """http（tcp 轉發）和 https（tailscale serve）兩個入口：各自一組埠、各自換票，互相不能冒用。"""
    HTTPS = "https://laptop.test"
    serve, request, exchange = ToolProxyTest.serve, ToolProxyTest.request, ToolProxyTest.exchange

    def setUp(self):
        ToolProxyTest.setUp(self)
        self.secure = self.serve(make_proxy(self.HTTPS, "K1", self.tool.server_port, self.local.server_port,
                                            offset=100))

    def ticket_for(self, origin, tool="K1"):
        status, _, body = self.request(self.remote, "/api/tools/ticket", json.dumps({"id": tool}),
                                       {"Authorization": "Bearer " + self.key, "Origin": origin})
        self.assertEqual(status, 200)
        return json.loads(body)["result"]

    def secure_request(self, path, body=None, headers=None):
        return self.request(self.secure, path, body, {"Host": "laptop.test:18901", **(headers or {})})

    def test_ticket_port_follows_the_page_entry(self):
        self.assertEqual(self.ticket_for(ROOM)["port"], 18801)
        self.assertEqual(self.ticket_for(self.HTTPS)["port"], 18901)
        self.assertEqual(self.ticket_for(self.HTTPS, "K0")["port"], 18900)
        self.assertEqual(self.ticket_for("")["port"], 18801)       # 沒帶 Origin（不是瀏覽器）照舊給 http 那組

    def test_each_entry_logs_in_on_its_own_ports(self):
        status, headers, _ = self.exchange(self.ticket_for(ROOM)["ticket"])
        self.assertEqual(status, 204)
        self.assertNotIn("Secure", headers["Set-Cookie"])
        plain = {"Cookie": headers["Set-Cookie"].split(";")[0]}
        self.assertEqual(self.request(self.proxy, "/api/data", headers=plain)[0], 200)

        status, headers, _ = self.secure_request("/.rooms-ticket", self.ticket_for(self.HTTPS)["ticket"],
                                                 {"Origin": self.HTTPS})
        self.assertEqual(status, 204)
        self.assertEqual(headers["Access-Control-Allow-Origin"], self.HTTPS)
        cookie = headers["Set-Cookie"]
        self.assertTrue(cookie.startswith("rooms_tool_K1_100="))
        self.assertIn("; Secure", cookie)
        secure = {"Cookie": cookie.split(";")[0]}
        status, response, _ = self.secure_request("/api/data", headers=secure)
        self.assertEqual(status, 200)
        self.assertEqual(response["Content-Security-Policy"], "frame-ancestors " + self.HTTPS)

    def test_entries_cannot_borrow_each_other(self):
        # 票：http 那組發的票，帶對 https 的 Host／Origin 也換不到；反過來一樣
        self.assertEqual(self.secure_request("/.rooms-ticket", self.ticket_for(ROOM)["ticket"],
                                             {"Origin": self.HTTPS})[0], 403)
        self.assertEqual(self.exchange(self.ticket_for(self.HTTPS)["ticket"])[0], 403)
        # 來源：拿對的票但 Origin 或 Host 是另一個入口的
        self.assertEqual(self.secure_request("/.rooms-ticket", self.ticket_for(self.HTTPS)["ticket"],
                                             {"Origin": ROOM})[0], 403)
        self.assertEqual(self.request(self.secure, "/.rooms-ticket", self.ticket_for(self.HTTPS)["ticket"],
                                      {"Origin": self.HTTPS})[0], 403)      # Host 是 http 那組的 18801
        # 登入：一組的 cookie 改名送到另一組也不算
        _, headers, _ = self.exchange(self.ticket_for(ROOM)["ticket"])
        plain = headers["Set-Cookie"].split(";")[0]
        self.assertEqual(self.secure_request("/", headers={"Cookie": plain.replace("rooms_tool_K1=", "rooms_tool_K1_100=")})[0], 403)
        _, headers, _ = self.secure_request("/.rooms-ticket", self.ticket_for(self.HTTPS)["ticket"], {"Origin": self.HTTPS})
        secure = headers["Set-Cookie"].split(";")[0]
        self.assertEqual(self.request(self.proxy, "/", headers={"Cookie": secure.replace("rooms_tool_K1_100=", "rooms_tool_K1=")})[0], 403)
        self.assertEqual(len(self.tool.calls), 0)

    def test_origin_arguments(self):
        import argparse
        from rooms.tool_proxy import _origin
        self.assertEqual(_origin("http://laptop.test:8775"), ("http://laptop.test:8775", 0))
        self.assertEqual(_origin("https://laptop.test"), ("https://laptop.test", 100))
        self.assertEqual(_origin("https://laptop.test=+100"), ("https://laptop.test", 100))
        for bad in ("https://laptop.test=+200", "http://laptop.test:8775=+100", "https://laptop.test/", "laptop.test"):
            with self.assertRaises(argparse.ArgumentTypeError):
                _origin(bad)
