import unittest

from rooms.cli import tools_text


class ToolsTextTest(unittest.TestCase):
    def test_lists_only_this_rooms_tools_with_how_to_read(self):
        ov = {"tools": [
            {"id": "K1", "name": "儀表板", "rooms": ["R1"], "note": "每天的流量", "url": "http://x/", "data": "curl -s http://x/api/data"},
            {"id": "K2", "name": "資料庫", "rooms": ["R1", "R2"], "note": "", "url": "http://y/"},
            {"id": "K3", "name": "別房的", "rooms": ["R9"], "url": "http://z/"}]}
        text = tools_text(ov, ["R1"])
        self.assertIn("儀表板（K1）：每天的流量｜讀資料：`curl -s http://x/api/data`", text)
        self.assertIn("資料庫（K2）：沒有說明｜網頁 http://y/（沒有登記資料讀法）", text)
        self.assertNotIn("別房的", text)
        self.assertEqual(tools_text(ov, ["R5"]), "")
        self.assertEqual(tools_text({}, ["R1"]), "")


if __name__ == "__main__":
    unittest.main()
