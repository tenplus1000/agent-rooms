"""Run with python3 -m rooms.friends.lab. Two ephemeral cores, no production routes."""
from contextlib import contextmanager, ExitStack
from http.server import ThreadingHTTPServer
import os
from pathlib import Path
import re
import json
import subprocess
import sys
import tempfile
import threading

from rooms.core import Core, RoomError, USER
from rooms.server import make_handler
from . import relay
from .inbox import Assistant, Inbox


def lab_page():
    html = Path(__file__).with_name("page.html").read_text(encoding="utf-8")
    parts = Path(__file__).with_name("lab.html").read_text(encoding="utf-8").split("<!--split-->")
    for label, part in zip(("login", "controls", "client"), parts, strict=True):
        html = html.replace("<!--" + label + "-->", part)
    return html.encode()


def handler(box):
    # Reuse the normal remote-entry authentication, never the local self-reported identity.
    class Lab(make_handler(box.core, remote=True)):
        def _dispatch(self, method):
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
                return self.send_error(403)
            if method == "GET" and self.path == "/friends":
                return self._send(200, lab_page(), "text/html; charset=utf-8")
            if self.path != "/api/friends" or method not in ("GET", "POST"):
                return self.send_error(404)
            if method == "POST":
                length = self.headers.get("Content-Length", "")
                if not re.fullmatch("[0-9]{1,5}", length) or not 0 < int(length) <= 32768:
                    self.close_connection = True
                    return self.send_error(413)
            return super()._dispatch(method)

        def _body(self):
            body = super()._body()
            if not isinstance(body, dict):
                raise ValueError("invalid request")
            return body

        def _route(self, method, path, a, actor):
            if actor != USER or self.headers.get("X-Rooms-Signature") or not self._bearer_token():
                raise RoomError("僅限本人的使用者鑰匙", 403)
            if method == "GET":
                return box.request()
            a.pop("as", None)
            try:
                if a.get("op") == "lab-status":
                    with box.lock:
                        if a["status"] not in ("idle", "busy", "closed"):
                            raise ValueError("invalid status")
                        box.assistants[a["agent"]].status = a["status"]
                        return box.view()
                if a.get("op") == "lab-dm":
                    sid = box.state["agent"]
                    box.core.open_dm(USER, sid)
                    box.core.dm_typed(sid, "本機測試主人來訊")
                    return box.request()
                return box.request(**a)
            except (KeyError, TypeError, RecursionError, AttributeError):
                raise RoomError("請檢查邀請或重新整理")
            except OSError:
                raise RoomError("中繼離線", 503)

        def send_header(self, keyword, value):
            if keyword.lower() == "cache-control":
                value = "no-store"
            super().send_header(keyword, value)

        def _core_headers(self):
            self.send_header("Content-Security-Policy", "default-src 'none'; connect-src 'self'; "
                             "script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'; "
                             "base-uri 'none'; form-action 'none'")
            self.send_header("Referrer-Policy", "no-referrer")
            super()._core_headers()

    return Lab


@contextmanager
def serving(server):
    worker = threading.Thread(target=server.serve_forever, args=(.05,), daemon=True)
    worker.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def test_assistant(message, note, *, probe=None):
    """No room API, auth, window, history, environment or tool handles in the child."""
    cmd = [sys.executable, "-I", "-B", "-S", str(Path(__file__).with_name("worker.py"))]
    if probe:
        cmd += ["--probe", str(probe)]
    result = subprocess.run(cmd, input=json.dumps([message, note]).encode(), capture_output=True,
                            timeout=4, env={}, cwd="/", close_fds=True, check=True)
    return json.loads(result.stdout)


@contextmanager
def lab():
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        owner = relay.token()
        queue = relay.Queue(root / "relay.db")
        port = stack.enter_context(serving(relay.server(queue, registration=owner)))
        endpoints = []
        stop = threading.Event()
        for n, name in enumerate(("小安", "小林")):
            core = Core(root / str(n))
            core.register("assistant", "test", ("排程助手", "活動助手")[n])
            core.register("alternate", "test", "值班助手")
            core.register("third", "test", "備援助手")
            adapters = {sid: Assistant(test_assistant, "idle") for sid in ("assistant", "alternate", "third")}
            box = Inbox(core, name, relay.Client(port, registration=None if n else owner), adapters)
            box.request("settings", contacts=["assistant"])
            addr = stack.enter_context(serving(ThreadingHTTPServer((relay.HOST, 0), handler(box))))
            endpoints.append((name, f"http://{relay.HOST}:{addr}/friends", core.issue_key(USER, USER)["key"], box))

        # In a two-core lab the destination of an invitation is unambiguous.
        for n in range(2):
            endpoints[n][-1].invite_base = endpoints[1-n][1]

        def pump():
            while not stop.wait(.4):
                queue.purge()
                for _, _, _, box in endpoints:
                    box.sync()

        worker = threading.Thread(target=pump, daemon=True)
        worker.start()
        try:
            yield endpoints
        finally:
            stop.set()
            worker.join()


if __name__ == "__main__":
    os.environ.pop("ROOMS_FCM_SERVICE_ACCOUNT", None)
    with lab() as demo:
        for label, url, key, _ in demo:
            print(label, url, "測試鑰匙", key, flush=True)
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
