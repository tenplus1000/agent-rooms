"""本機、遠端 HTTP 事件串流，包含心跳、驗證與回收連線。"""
import contextlib
import http.client
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

from rooms import server
from rooms.core import Core, USER


class RecordingServer(ThreadingHTTPServer):
    def __init__(self, handler):
        super().__init__(("127.0.0.1", 0), handler)
        self.request_threads = []

    def process_request_thread(self, request, client_address):
        self.request_threads.append(threading.current_thread())
        super().process_request_thread(request, client_address)


class OverviewEventsTest(unittest.TestCase):
    def setUp(self):
        self.contexts = contextlib.ExitStack()
        self.addCleanup(self.contexts.close)
        self.core = Core(self.contexts.enter_context(tempfile.TemporaryDirectory()))

    def serve(self, remote=False):
        httpd = RecordingServer(server.make_handler(self.core, remote=remote))
        self.addCleanup(httpd.server_close)
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(httpd.shutdown)
        return httpd

    def connect(self, httpd, key=None, path="/api/events"):
        conn = http.client.HTTPConnection(*httpd.server_address, timeout=2)
        self.addCleanup(conn.close)
        conn.request("GET", path, headers={"Authorization": f"Bearer {key}"} if key else {})
        response = conn.getresponse()
        self.addCleanup(response.close)
        return response

    def frame(self, response):
        line = response.readline()
        self.assertEqual(response.readline(), b"\n")
        return line

    def test_stream_starts_with_update_then_pushes_commits(self):
        self.contexts.enter_context(mock.patch.object(server, "SSE_HEARTBEAT_SECONDS", 0.5))
        response = self.connect(self.serve())
        self.assertEqual(response.status, 200)
        self.assertTrue(response.getheader("Content-Type").startswith("text/event-stream"))
        self.assertEqual(self.frame(response), b"data: update\n")
        self.core.create_room(USER, "房")
        self.assertEqual(self.frame(response), b"data: update\n")
        self.assertIsNone(self.core.spawn_claim())       # 空佇列不用推更新
        self.assertEqual(self.frame(response), b": heartbeat\n")
        self.core.calendar_add(USER, "2026-12-20", "開會")
        self.assertEqual(self.frame(response), b"data: update\n")

    def test_remote_entry_requires_bearer_and_closes_revoked_stream(self):
        httpd = self.serve(remote=True)
        user_key = self.core.issue_key(USER, USER)["key"]
        self.core.register("member", "codex", "成員")
        member_key = self.core.issue_key(USER, "member")["key"]
        for key, path in ((None, "/api/events"), ("wrong", "/api/events"),
                          (None, f"/api/events?key={user_key}&as={USER}")):
            with self.connect(httpd, key, path) as response:
                self.assertEqual(response.status, 401)
                response.read()
        with self.connect(httpd, member_key) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(self.frame(response), b"data: update\n")
        with self.connect(httpd, user_key) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(self.frame(response), b"data: update\n")
            self.core.revoke_keys(USER, USER)
            self.assertEqual(response.read(), b"")

    def test_disconnecting_exits_request_thread_and_frees_slot(self):
        self.contexts.enter_context(mock.patch.object(server, "SSE_MAX_CONNECTIONS", 1))
        self.contexts.enter_context(mock.patch.object(server, "SSE_HEARTBEAT_SECONDS", 0.05))
        httpd = self.serve()
        for _ in range(3):
            with self.connect(httpd) as active:
                self.assertEqual(active.status, 200)
                self.assertEqual(self.frame(active), b"data: update\n")
                request_thread = httpd.request_threads[-1]
                with self.connect(httpd) as refused:
                    self.assertEqual(refused.status, 503)
                    refused.read()
            request_thread.join(timeout=2)
            self.assertFalse(request_thread.is_alive())
