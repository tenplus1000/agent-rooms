"""核心慢下來時要看得出是誰：處理太久的請求、存太久的狀態檔都記進 data/slow.jsonl。"""
import json
import tempfile
import time
import unittest
from unittest import mock

from rooms import server
from rooms.core import Core, USER
from tests.http_case import request_bytes


class SlowLog(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.core = Core(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def rows(self):
        path = self.core.data / "slow.jsonl"
        return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def get(self, path):
        return request_bytes(server.make_handler(self.core), "GET", path, {}, timeout=10)

    def test_a_slow_request_is_written_down_with_who_and_what(self):
        real = self.core.overview
        with mock.patch.object(server, "SLOW_REQUEST", 0.2), \
                mock.patch.object(self.core, "overview", side_effect=lambda *a, **k: (time.sleep(0.3), real(*a, **k))[1]):
            status, _ = self.get(f"/api/overview?as={USER}")
        self.assertEqual(status, 200)
        row = self.rows()[-1]
        self.assertEqual((row["what"], row["method"], row["path"], row["actor"]), ("request", "GET", "/api/overview", USER))
        self.assertGreaterEqual(row["sec"], 0.2)

    def test_quick_requests_and_long_polls_are_not_written(self):
        self.core.register("s-a", "claude", "甲")
        with mock.patch.object(server, "SLOW_REQUEST", 0.2):
            self.get(f"/api/overview?as={USER}")
            status, _ = self.get("/api/listen?as=s-a&session=s-a&wait=0.4")     # 長輪詢等滿也不算慢
        self.assertEqual(status, 200)
        self.assertEqual(self.rows(), [])

    def test_a_slow_save_is_written_down(self):
        self.core.SLOW_SAVE = 0
        self.core.create_room(USER, "房")
        row = self.rows()[-1]
        self.assertEqual(row["what"], "save")
        self.assertIn("mb", row)


if __name__ == "__main__":
    unittest.main()
