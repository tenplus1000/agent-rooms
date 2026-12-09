import os
os.environ["ROOMS_JUDGE"] = "off"
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from rooms.core import Core, RoomError, USER


class GateModeTest(unittest.TestCase):
    """授權判官的房間模式：每間房各自一個開關，hook 從 gates.json 依 session 查。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.core = Core(self._tmp.name)
        self.core.register("s-host", "claude", "主持")
        self.core.register("s-other", "claude", "旁人")
        self.core.register("s-free", "claude", "沒進房")
        self.a = self.core.create_room("s-host", "A")["room_id"]
        self.b = self.core.create_room("s-other", "B")["room_id"]
        self.core.move("s-host", "s-host", self.a)
        self.core.move("s-other", "s-other", self.b)

    def tearDown(self):
        self._tmp.cleanup()

    def gates(self):
        return json.loads((Path(self._tmp.name) / "gates.json").read_text(encoding="utf-8"))

    def test_default_is_off_and_rooms_are_independent(self):
        g = self.gates()
        self.assertEqual(g["version"], 1)
        self.assertEqual(g["sessions"]["s-host"], {"room_id": self.a, "mode": "off", "kind": "claude", "name": "主持",
                                                   "global": False})
        self.core.set_gate(USER, self.a, "observe")
        g = self.gates()
        self.assertEqual(g["sessions"]["s-host"]["mode"], "observe")
        self.assertEqual(g["sessions"]["s-other"]["mode"], "off")      # 別間不受影響
        self.assertEqual(g["sessions"]["s-free"]["mode"], "off")         # 沒進房：跟著全域（還沒有維修房＝關）
        self.assertEqual(g["default"], {"room_id": None, "mode": "off"})
        self.core.set_gate(USER, self.a, "off")
        self.assertEqual(self.gates()["sessions"]["s-host"]["mode"], "off")

    def test_members_follow_the_room_they_are_in(self):
        self.core.set_gate(USER, self.a, "observe")
        self.core.move(USER, "s-free", self.a)                            # 後加入的成員也跟著房間的模式
        self.assertEqual(self.gates()["sessions"]["s-free"]["mode"], "observe")
        self.core.move(USER, "s-free", self.b)
        self.assertEqual(self.gates()["sessions"]["s-free"]["mode"], "off")

    def test_enforce_refused_until_ready(self):
        with self.assertRaises(RoomError):
            self.core.set_gate(USER, self.a, "enforce")
        self.assertEqual(self.gates()["rooms"][self.a], "off")
        self.assertFalse(self.gates()["enforce_ready"])
        with mock.patch.dict(os.environ, {"ROOMS_GATE_ENFORCE": "ready"}):
            self.assertEqual(self.core.set_gate(USER, self.a, "enforce")["gate"], "enforce")

    def test_only_user_or_maintainer_can_switch(self):
        with self.assertRaises(RoomError):
            self.core.set_gate("s-host", self.a, "observe")              # 房主本人是被判官看的人，不能自己切
        with self.assertRaises(RoomError):
            self.core.set_gate(USER, self.a, "on")

    def test_sessions_outside_rooms_follow_the_maintainer_room(self):
        self.core.register("s-m", "claude", "維修")
        self.core.set_global(USER, "s-m", "maintainer", "維修")
        home = self.core.desk(USER, "s-m")["room_id"]
        self.core.set_gate(USER, home, "observe")
        g = self.gates()
        self.assertEqual(g["default"], {"room_id": home, "mode": "observe"})   # 沒登記過的對話 hook 用這個
        self.assertEqual(g["sessions"]["s-free"]["mode"], "observe")
        self.assertTrue(g["sessions"]["s-free"]["global"])
        self.assertEqual(g["sessions"]["s-m"]["mode"], "observe")              # 維修自己（不在房裡）也一樣
        self.assertEqual(g["sessions"]["s-host"]["mode"], "off")               # 在房裡的照自己那間
        self.core.move(USER, "s-free", self.a)
        self.assertEqual(self.gates()["sessions"]["s-free"]["mode"], "off")
        self.core.set_gate(USER, home, "off")
        self.assertEqual(self.gates()["default"]["mode"], "off")

    def test_switch_is_logged_in_room(self):
        self.core.set_gate(USER, self.a, "observe")
        last = self.core.events[self.a][-1]
        self.assertEqual((last["type"], last["mode"], last["before"]), ("gate", "observe", "off"))


if __name__ == "__main__":
    unittest.main()
