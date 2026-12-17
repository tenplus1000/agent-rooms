"""room adopt：把已存在的對話叫進房間當背景成員。"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from rooms import cli, dispatch


class AdoptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.a1, self.a2 = self.tmp / "claude-a", self.tmp / "claude-b"
        self.codex = self.tmp / "codex"
        (self.a1 / "projects" / "-w").mkdir(parents=True)
        (self.a1 / "projects" / "-w" / "s-1.jsonl").write_text(json.dumps({"type": "user", "cwd": str(self.tmp)}) + "\n")
        day = self.tmp / "sessions" / "2026" / "12" / "17"
        day.mkdir(parents=True)
        (day / "rollout-2026-12-17T00-00-00-t-1.jsonl").write_text("{}\n")
        self.calls = []

        def call(method, path, actor=None, **params):
            self.calls.append((method, path, actor, params))
            if path.startswith("/api/rooms/"):
                return {"owner": "s-host"}
            if path == "/api/overview":
                return {"globals": {}, "agents": []}
            return {}
        self.p = [mock.patch.object(cli, "call", side_effect=call), mock.patch.object(cli, "show"),
                  mock.patch.object(dispatch, "CLAUDE_NAMES", {"one": str(self.a1), "two": str(self.a2)}),
                  mock.patch.object(dispatch, "NAMES", {str(self.codex): "cx"}),
                  mock.patch.object(dispatch, "CLAUDE_MEMBERS", str(self.tmp / "cm")),
                  mock.patch.object(dispatch, "CODEX_MEMBERS", str(self.tmp / "xm")),
                  mock.patch.object(dispatch, "CODEX_HOMES", str(self.tmp / "xh")),
                  mock.patch.object(dispatch, "WSL_SESSIONS", str(self.tmp / "sessions")),
                  mock.patch.object(dispatch, "claude_homes", return_value=[str(self.a1)]),
                  mock.patch.object(dispatch, "claude_running", return_value=False)]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()

    def paths(self):
        return [(m, p, a) for m, p, a, _ in self.calls if m == "POST"]

    def test_claude_on_another_account_copies_the_conversation_and_joins_as_a_background_member(self):
        cli.adopt("s-host", "R1", "s-1", "two", name="鯨魚", model="haiku")
        self.assertTrue((self.a2 / "projects" / "-w" / "s-1.jsonl").exists())
        member = json.loads((self.tmp / "cm" / "s-1.json").read_text())
        self.assertEqual((member["home"], member["cwd"], member["model"], member["started"]), (str(self.a2), str(self.tmp), "haiku", True))
        reg = next(p for m, path, a, p in self.calls if path == "/api/register")
        self.assertEqual(reg["spawned_by"], "s-host")
        self.assertIn(("POST", "/api/move", "s-1"), self.paths())
        off = next((a, p) for m, path, a, p in self.calls if path == "/api/off")
        self.assertEqual(off, ("s-host", {"session": "s-1", "on": False}))     # 別人標線上：沒有視窗也叫醒

    def test_codex_records_the_account_without_moving_files(self):
        cli.adopt("s-host", "R1", "t-1", "cx", name="烏龜")
        self.assertEqual(json.loads((self.tmp / "xm" / "t-1.json").read_text())["home"], str(self.codex))
        self.assertEqual((self.tmp / "xh" / "t-1").read_text(), str(self.codex))

    def test_only_user_globals_or_the_host_and_not_yourself(self):
        with self.assertRaises(SystemExit):
            cli.adopt("s-stranger", "R1", "s-1", "one", name="x")
        with self.assertRaises(SystemExit):
            cli.adopt("s-1", "R1", "s-1", "one", name="x")
        with self.assertRaises(SystemExit):
            cli.adopt("s-host", "R1", "s-missing", "one", name="x")
        with self.assertRaises(SystemExit):
            cli.adopt("s-host", "R1", "s-1", "沒有的帳號", name="x")


if __name__ == "__main__":
    unittest.main()


class ModelTest(AdoptTest):
    """room model：換背景成員的模型（下一輪生效）；自己開視窗的對話換不了。"""
    def test_background_claude_member_gets_the_new_model(self):
        cli.adopt("s-host", "R1", "s-1", "one", name="鯨魚")
        cli.set_model("s-host", "R1", "s-1", "haiku", "low")
        member = json.loads((self.tmp / "cm" / "s-1.json").read_text())
        self.assertEqual((member["model"], member["effort"]), ("haiku", "low"))
        cli.set_model("s-host", "R1", "s-1", "default")
        self.assertIsNone(json.loads((self.tmp / "cm" / "s-1.json").read_text())["model"])

    def test_codex_model_is_checked_first(self):
        cli.adopt("s-host", "R1", "t-1", "cx", name="烏龜")
        with mock.patch.object(dispatch, "check_model", side_effect=RuntimeError("沒有這個模型")):
            with self.assertRaises(SystemExit):
                cli.set_model("s-host", "R1", "t-1", "no-such")
        with mock.patch.object(dispatch, "check_model"):
            cli.set_model("s-host", "R1", "t-1", "some-model")
        self.assertEqual(json.loads((self.tmp / "xm" / "t-1.json").read_text())["model"], "some-model")

    def test_a_window_conversation_is_refused_with_the_reason(self):
        with self.assertRaises(SystemExit) as got:
            cli.set_model("s-host", "R1", "s-window", "haiku")
        self.assertIn("自己開視窗", str(got.exception))
        with self.assertRaises(SystemExit):
            cli.set_model("s-stranger", "R1", "s-1", "haiku")
