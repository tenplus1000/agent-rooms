import os
os.environ["ROOMS_JUDGE"] = "off"
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

from rooms import cli, dispatch, fire
from rooms.core import Core
from rooms.server import make_handler


class FireMemberTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.core = Core(self._tmp.name)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.fired = []
        self.fail = None

        def fake_fire(trigger, token, text):
            if self.fail:
                raise self.fail
            self.fired.append((trigger, token, text))
            return f"cse_{len(self.fired)}"

        self.patches = [mock.patch.object(cli, "BASE", base), mock.patch.object(dispatch, "BASE", base),
                        mock.patch.object(fire, "fire", fake_fire),
                        mock.patch.object(fire, "STATE_DIR", os.path.join(self._tmp.name, "fire")),
                        mock.patch.dict(os.environ, {"ROOMS_DATA_DIR": self._tmp.name})]
        for p in self.patches:
            p.start()
        self.core.register("s-a", "claude", "甲")
        self.core.register("cloud-x", "cloud", "雲雲")
        self.room = self.core.create_room("s-a", "房")["room_id"]
        for sid in ("s-a", "cloud-x"):
            self.core.move(sid, sid, self.room)
        self.core.listen("cloud-x", wait=0)
        self.worker = fire.FireWorker("cloud-x", "trig_x", token="t")

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def step(self, now):
        got = self.core.listen("cloud-x", wait=0, triggers_only=True, consume=False, heartbeat=False)
        if not got["events"]:
            return "empty"
        return self.worker.step(got["room_id"], got["events"], now=now)

    def ack_all(self):
        got = self.core.listen("cloud-x", wait=0, consume=False, heartbeat=False)
        if got["events"]:
            self.core.ack("cloud-x", got["room_id"], got["events"][-1]["seq"])

    def test_members_from_env(self):
        with mock.patch.dict(os.environ, {"ROOMS_FIRE_MEMBERS": "cloud-x=trig_1, bad, y=trig_2"}):
            self.assertEqual(fire.members(), {"cloud-x": "trig_1", "y": "trig_2"})

    def test_fires_once_per_batch_until_acked(self):
        self.core.post("s-a", self.room, "@雲雲 看一下")
        self.assertEqual(self.step(1000), "fired")
        self.assertEqual(self.fired[0][0], "trig_x")
        self.assertIn(self.room, self.fired[0][2])                      # 提示寫哪間房
        self.core.post("s-a", self.room, "@雲雲 還有這個")               # 它還在處理：不重按
        self.assertEqual(self.step(1010), "busy")
        self.assertEqual(len(self.fired), 1)
        self.ack_all()                                                  # 它醒來把兩則都處理了
        self.assertEqual(self.step(1020), "empty")
        self.assertEqual(len(self.fired), 1)

    def test_new_message_after_partial_ack_fires_again(self):
        self.core.post("s-a", self.room, "@雲雲 第一件")
        self.step(1000)
        got = self.core.listen("cloud-x", wait=0, consume=False, heartbeat=False)
        self.core.ack("cloud-x", got["room_id"], got["events"][-1]["seq"])  # 處理完第一件
        self.core.post("s-a", self.room, "@雲雲 第二件")                 # 它處理完之後才來的
        self.assertEqual(self.step(1030), "fired")
        self.assertEqual(len(self.fired), 2)

    def test_no_ack_tells_sender_once_then_waits_for_new(self):
        self.core.post("s-a", self.room, "@雲雲 在嗎")
        self.step(1000)
        self.assertEqual(self.step(1000 + fire.GRACE + 1), "silent")
        self.assertEqual(self.step(1000 + fire.GRACE + 20), "waiting")  # 不重複通知、不重按
        agent = next(a for a in self.core.overview()["agents"] if a["session"] == "cloud-x")
        self.assertEqual(agent["delivery"]["action"], "no_reply")
        self.core.post("s-a", self.room, "@雲雲 再找一次")
        self.assertEqual(self.step(1000 + fire.GRACE + 40), "fired")

    def test_failed_fire_retries_next_round(self):
        self.core.post("s-a", self.room, "@雲雲 在嗎")
        self.fail = RuntimeError("HTTP 401")
        self.assertEqual(self.step(1000), "failed")
        agent = next(a for a in self.core.overview()["agents"] if a["session"] == "cloud-x")
        self.assertEqual(agent["delivery"]["action"], "fire_failed")
        self.fail = None
        self.assertEqual(self.step(1015), "fired")

    def test_done_after_ack_clears_waiting(self):
        self.core.post("s-a", self.room, "@雲雲 看一下")
        self.step(1000)
        self.assertTrue(self.worker.waiting)
        self.ack_all()
        self.worker.done()
        agent = next(a for a in self.core.overview()["agents"] if a["session"] == "cloud-x")
        self.assertEqual(agent["delivery"]["action"], "fired_done")
        self.assertFalse(self.worker.waiting)

    def test_seq_is_per_room(self):
        """另一間房的流水號比較大，不能擋住這間房的新訊息。"""
        self.worker.state = {"R99": {"seq": 500, "at": 1000, "silent": 0}}
        self.core.post("s-a", self.room, "@雲雲 在嗎")
        self.assertEqual(self.step(1010), "fired")

    def test_cap_per_hour(self):
        for k in range(fire.CAP):
            self.worker.sent.append(1000 + k)
        self.core.post("s-a", self.room, "@雲雲 在嗎")
        self.assertEqual(self.step(1100), "capped")
        self.assertEqual(self.fired, [])

    def test_background_chat_does_not_fire(self):
        self.core.post("s-a", self.room, "大家好")
        self.assertEqual(self.step(1000), "empty")
        self.assertEqual(self.fired, [])

    def test_targets_include_fire_member_without_room(self):
        agents = [{"session": "cloud-x", "kind": "cloud"}]
        wanted, _ = dispatch.targets(agents, {}, {"cloud-x": "trig_x"})
        self.assertEqual(wanted, {"cloud-x": "cloud"})


if __name__ == "__main__":
    unittest.main()
