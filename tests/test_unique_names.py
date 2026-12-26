"""成員名字不能重複，連下線的也算：接手的新成員同名時，@ 會找錯人、畫面上分不出是誰。"""
import tempfile
import unittest

from rooms.core import Core, RoomError, USER


class UniqueNameTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.core = Core(tmp.name)
        self.core.register("old", "codex", "動畫")
        self.core.set_off(USER, "old", True, "交接完")

    def test_new_member_cannot_take_an_existing_name(self):
        with self.assertRaises(RoomError) as got:
            self.core.register("new", "codex", "動畫", spawned_by=None)
        self.assertIn("動畫", str(got.exception))
        self.assertNotIn("new", self.core.state["agents"])

    def test_name_free_check_before_spawning(self):
        with self.assertRaises(RoomError):
            self.core.name_free("動畫")
        self.assertEqual(self.core.name_free("動畫二"), {"free": True})

    def test_reregistering_the_same_member_still_works(self):
        self.core.register("old", "codex", "動畫")          # 同一個人再登記一次，不算撞名
        self.core.register("y", "claude", "乙")
        self.assertEqual(self.core.state["agents"]["y"]["name"], "乙")


if __name__ == "__main__":
    unittest.main()
