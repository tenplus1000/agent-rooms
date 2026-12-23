"""Android push registration and delivery with a fake FCM HTTP v1 transport."""
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from http.server import ThreadingHTTPServer
from unittest.mock import Mock, patch

from rooms import fcm
from rooms.core import Core, USER
from rooms.server import make_handler


class FcmTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch.dict(os.environ, ROOMS_FCM_SERVICE_ACCOUNT=""):
            self.core = Core(tmp.name)
        self.assertIsNone(self.core._fcm)
        self.key = self.core.issue_key(USER, USER)["key"]
        self.core.register("agent1", "claude", "Maple")
        self.member = self.core.issue_key(USER, "agent1")["key"]
        self.room = self.core.create_room(USER, "Orchard", owner="agent1")["room_id"]
        self.device = str(uuid.uuid4())
        self.session = Mock()
        self.session.post.return_value.ok = True
        self.fcm = fcm.Pusher(self.core.data / "push", "demo", self.session)
        self.addCleanup(self.fcm.worker.shutdown)
        self.core._fcm = self.fcm
        self.core._push = Mock()

    def post(self, key, token, **more):
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core, remote=True))
        with server:
            thread = threading.Thread(target=server.handle_request, daemon=True)
            thread.start()
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/api/push/fcm",
                                         json.dumps({"device": self.device, "token": token, "as": USER, **more}).encode(),
                                         {"Authorization": "Bearer " + key, "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=4) as response:
                    self.assertNotIn("token", json.loads(response.read())["result"])
                    return response.status
            except urllib.error.HTTPError as error:
                return error.code

    def send(self):
        self.core._push_post(self.room, "agent1", [USER], False, False)
        self.fcm.worker.submit(lambda: None).result(timeout=2)

    def test_user_only_rotation_privacy_and_unsubscribe(self):
        self.assertEqual(self.post("bad", "test"), 401)
        self.assertEqual(self.post(self.member, "test"), 403)
        self.assertEqual(self.post(self.key, None), 400)
        self.assertEqual(self.post(self.key, "a b"), 400)
        self.assertEqual(self.post(self.key, "old"), 200)
        self.assertEqual(self.post(self.key, "new"), 200)
        self.assertNotIn(self.key, self.fcm.path.read_text())
        self.assertEqual(self.fcm.path.stat().st_mode & 0o777, 0o600)
        self.send()
        self.session.post.assert_called_once()
        args, kwargs = self.session.post.call_args
        self.assertEqual(args[0], "https://fcm.googleapis.com/v1/projects/demo/messages:send")
        message = kwargs["json"]["message"]
        self.assertEqual(message["token"], "new")
        self.assertNotIn("notification", message)
        self.assertEqual(set(message["data"]), {"title", "body", "kind", "room", "tag", "device"})
        self.assertEqual(message["data"]["body"], self.core._push.notify.call_args.args[1]["body"])
        self.assertEqual(message["data"]["device"], self.device)
        self.assertEqual(self.post(self.key, ""), 200)
        self.send()
        self.session.post.assert_called_once()

    def test_text_only_for_the_phone_that_asked(self):
        for more, wanted in (({}, None), ({"text": True}, "Maple: fake secret"), ({"text": False}, None)):
            self.assertEqual(self.post(self.key, "token", **more), 200)
            self.core._push_post(self.room, "agent1", [USER], False, False, text="fake secret")
            self.fcm.worker.submit(lambda: None).result(timeout=2)
            data = self.session.post.call_args.kwargs["json"]["message"]["data"]
            self.assertEqual((data.get("text") or "").replace("：", ": ") or None, wanted)
            if not wanted:
                self.assertNotIn("fake secret", json.dumps(data))

    def test_disabled_and_revoked_keep_web_push(self):
        self.core._fcm = None
        self.assertEqual(self.post(self.key, "test"), 503)
        self.send()
        self.core._fcm = self.fcm
        self.assertEqual(self.post(self.key, "test"), 200)
        self.core.revoke_keys(USER, USER)
        self.send()
        self.assertEqual(self.core._push.notify.call_count, 2)
        self.session.post.assert_not_called()
        self.assertFalse(self.fcm.rows)

    def test_only_unregistered_deletes_a_token(self):
        self.post(self.key, "test")
        response = self.session.post.return_value
        response.ok = False
        response.status_code = 404
        response.json.return_value = {"error": {"details": []}}
        self.send()
        self.assertIn(self.device, self.fcm.rows)
        response.json.return_value = {"error": {"details": [{"errorCode": "UNREGISTERED"}]}}
        self.send()
        self.assertFalse(self.fcm.rows)
        self.assertEqual(json.loads(self.fcm.path.read_text()), {})

    def test_rotation_during_delivery(self):
        self.post(self.key, "old")
        def rotate(*args, **kwargs):
            self.post(self.key, "fresh")
            response = Mock(ok=False)
            response.json.return_value = {"error": {"details": [{"errorCode": "UNREGISTERED"}]}}
            return response
        self.session.post.side_effect = rotate
        self.send()
        self.assertEqual(self.fcm.rows[self.device]["token"], "fresh")
