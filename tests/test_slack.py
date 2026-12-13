import os
os.environ["ROOMS_JUDGE"] = "off"
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

from rooms import cli, dispatch, slack
from rooms.core import Core, USER
from rooms.server import make_handler


class FakeSlack:
    """假的 Slack：記下發的文，討論串回覆由測試放進去。"""

    def __init__(self):
        self.posts = []          # [(ts, text)]
        self.replies = {}        # ts -> [msg]
        self.fail = None

    def __call__(self, method, token, params=None, body=None):
        if method == "chat.postMessage":
            if self.fail:
                raise self.fail
            ts = f"{1000 + len(self.posts)}.000100"
            self.posts.append((ts, body["text"]))
            return {"ok": True, "ts": ts}
        if method == "conversations.replies":
            ts = params["ts"]
            return {"ok": True, "messages": [{"ts": ts, "user": "UBOT"}] + self.replies.get(ts, [])}
        raise AssertionError(method)


class SlackMemberTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.core = Core(self._tmp.name)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.fake = FakeSlack()
        self.patches = [mock.patch.object(cli, "BASE", base), mock.patch.object(dispatch, "BASE", base),
                        mock.patch.object(slack, "slack", self.fake),
                        mock.patch.object(slack, "STATE_DIR", os.path.join(self._tmp.name, "slack")),
                        mock.patch.object(slack, "SEND_GAP", 0)]
        for p in self.patches:
            p.start()
        self.core.register("s-a", "claude", "甲")
        self.core.register("dots-x", "dots", "小點")
        self.room = self.core.create_room("s-a", "房")["room_id"]
        for sid in ("s-a", "dots-x"):
            self.core.move(sid, sid, self.room)
        self.core.listen("dots-x", wait=0)
        self.worker = slack.SlackWorker("dots-x", {"channel": "C1", "user": "UDOT"}, token="t")

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def pending(self):
        return self.core.listen("dots-x", wait=0, triggers_only=True, consume=False, heartbeat=False)

    def test_members_from_env(self):
        with mock.patch.dict(os.environ, {"ROOMS_SLACK_MEMBERS": "dots-x=C1:UDOT, bad, y=C2:U2"}):
            self.assertEqual(slack.members(), {"dots-x": {"channel": "C1", "user": "UDOT"},
                                               "y": {"channel": "C2", "user": "U2"}})

    def test_each_wake_is_its_own_post_with_context(self):
        self.core.post("s-a", self.room, "隨便聊聊")
        self.core.post("s-a", self.room, "@小點 第一件 <@U999>")
        self.core.post("s-a", self.room, "@小點 第二件")
        got = self.pending()
        self.worker.deliver(got["room_id"], got["events"])
        self.assertEqual(len(self.fake.posts), 2)                    # 不合併
        first, second = self.fake.posts[0][1], self.fake.posts[1][1]
        self.assertIn("前情", first)
        self.assertIn("隨便聊聊", first)
        self.assertIn("&lt;@U999&gt;", first)                         # 房裡寫的不會變成真的 @
        self.assertNotIn("前情", second)
        self.assertEqual(len(self.worker.state["sent"]), 2)
        self.assertEqual(self.pending()["events"], [])               # 都推進了
        agent = next(a for a in self.core.overview()["agents"] if a["session"] == "dots-x")
        self.assertEqual(agent["delivery"]["action"], "slack_sent")

    def test_reply_in_thread_is_posted_back_once(self):
        self.core.post("s-a", self.room, "@小點 幫看一下")
        got = self.pending()
        self.worker.deliver(got["room_id"], got["events"])
        ts = self.fake.posts[0][0]
        self.fake.replies[ts] = [{"ts": "2000.1", "user": "UOTHER", "text": "路人"},
                                 {"ts": "2000.2", "user": "UDOT", "text": "看好了 &lt;3 @甲"}]
        self.worker.poll()
        self.worker.poll()                                            # 第二次不重貼
        posts = [e for e in self.core.history(USER, self.room)
                 if e["type"] == "post" and e["from"] == "dots-x"]
        self.assertEqual([e["text"] for e in posts], ["看好了 <3 @甲"])
        self.assertIn("s-a", posts[0].get("wake", []))                # 回覆裡 @ 人照常叫醒

    def test_rejected_post_keeps_message(self):
        self.core.post("s-a", self.room, "@小點 在嗎")
        got = self.pending()
        self.fake.fail = slack.SlackError("not_in_channel")
        with mock.patch.object(slack.time, "sleep"):
            self.worker.deliver(got["room_id"], got["events"])
        self.assertEqual(len(self.pending()["events"]), 1)            # 留著，之後再試
        self.assertEqual(self.core.room(USER, self.room)["lit"], 1)

    def test_no_reply_tells_sender_not_maintainer(self):
        self.core.register("s-m", "claude", "維修")
        self.core.set_global(USER, "s-m", "maintainer")
        self.core.post("s-a", self.room, "@小點 在嗎")
        got = self.pending()
        self.worker.deliver(got["room_id"], got["events"])
        ts = self.fake.posts[0][0]
        self.worker.state["sent"][ts]["at"] -= slack.NO_REPLY + 1
        self.worker.poll()
        self.worker.poll()                                            # 只講一次
        rows = [e for e in self.core.history(USER, self.room) if e["type"] == "delivery"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["action"], "no_reply")
        self.assertEqual(rows[0]["wake"], ["s-a"])
        self.assertIn("沒回應", cli.line_for(rows[0], "房"))


if __name__ == "__main__":
    unittest.main()
