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


class GlobalContextBudgetTest(unittest.TestCase):
    def overview(self, n_rooms, text_len):
        import datetime
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        return {"agents": [], "rooms": [
            {"room_id": f"R{i}", "name": f"房{i}", "owner_name": "主持", "members": [{"session": f"s{i}", "name": f"甲{i}"}],
             "recent": [{"seq": 1, "at": now, "from": "甲", "text": "字" * text_len}]} for i in range(n_rooms)]}

    def test_room_summary_fits_the_budget(self):
        from rooms.cli import summary_of
        text = summary_of(self.overview(400, 300), 3000)
        self.assertLessEqual(len(text), 3000)
        self.assertIn("■ R0", text)

    def test_one_line_per_room_with_a_short_last_message(self):
        from rooms.cli import summary_of
        text = summary_of(self.overview(2, 300))
        self.assertIn("字" * 80, text)
        self.assertNotIn("字" * 81, text)

    def test_calls_that_do_not_fit_are_named_not_dropped(self):
        from rooms.cli import calls_text
        lines = [f"【房間 測試（R{i % 3}）｜來自 甲】" + "話" * 400 for i in range(40)]
        text = calls_text(lines, 3000)
        self.assertLessEqual(len(text), 3200)
        self.assertRegex(text, r"還有 \d+ 則沒放進來（R0、R1、R2）")
