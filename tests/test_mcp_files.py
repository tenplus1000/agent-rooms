"""MCP 的 room_say 能附檔：給本機路徑，或寫不了檔的成員直接給檔名與文字內容。"""
import importlib.util
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from rooms.core import Core
from rooms.identity import USER
from rooms.server import make_handler

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("rooms_mcp_server_files", REPO / "adapters" / "mcp" / "server.py")
mcp = importlib.util.module_from_spec(_spec)
_env = dict(os.environ)
_spec.loader.exec_module(mcp)
os.environ.clear()
os.environ.update(_env)


class McpSayFiles(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.core = Core(os.path.join(self._tmp.name, "data"))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.env = mock.patch.dict(os.environ, {"ROOMS_URL": f"http://127.0.0.1:{self.server.server_address[1]}"})
        self.env.start()
        self.core.register("cx", "codex", "找素材")
        self.room = self.core.create_room(USER, "發文")["room_id"]
        self.core.move("cx", "cx", self.room)

    def tearDown(self):
        self.env.stop()
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def test_text_and_path_attachments_land_in_the_room(self):
        path = os.path.join(self._tmp.name, "清單.csv")
        Path(path).write_text("a,b\n", encoding="utf-8")
        event = mcp.invoke("room_say", {"session": "cx", "text": "交件", "files": [
            {"name": "素材.md", "text": "# 三個故事\n"}, {"path": path}]})
        names = [f["name"] for f in event["files"]]
        self.assertEqual(names, ["素材.md", "清單.csv"])
        body, kind = self.core.read_file(USER, event["files"][0]["rel"])
        self.assertEqual((body.decode(), kind), ("# 三個故事\n", "text/plain; charset=utf-8"))

    def test_bad_attachment_is_refused_and_nothing_is_posted(self):
        with self.assertRaises(mcp.ToolError):
            mcp.invoke("room_say", {"session": "cx", "text": "交件", "files": [{"path": "/沒有/這個.md"}]})
        self.assertFalse([e for e in self.core.history(USER, self.room) if e.get("type") == "post"])
        self.assertIn("交件", mcp.invoke("room_say", {"session": "cx", "text": "交件"})["text"])
