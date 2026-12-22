import json
import os
import tempfile as _tmp
os.environ["ROOMS_DATA_DIR"] = _tmp.mkdtemp(prefix="rooms-test-data-")   # hook 會記對話原料：寫到暫存，不碰真的 data/
import unittest
from unittest import mock

from rooms import cli


class AutoRegisterTest(unittest.TestCase):
    """沒登記過的對話：使用者開口就登記成一個點，名字取工作資料夾，在做什麼取目標或第一句。"""

    def run_register(self, payload, acc=None, env="cli"):
        sent = []
        def quick(method, path, params):
            sent.append((path, dict(params)))
            return {"session": params.get("session")}
        with mock.patch.object(cli, "_quick", quick), mock.patch.object(cli, "acc_session", lambda s: acc or {}), \
                mock.patch.object(cli, "kind_of", lambda s: "claude"), mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": env}):
            cli.auto_register("s-1", payload)
        return sent

    def test_name_from_folder_and_role_from_objective(self):
        sent = self.run_register({"cwd": "/work/lyrics", "prompt": "幫我看"}, {"objective": "我要做寫歌器"})
        self.assertEqual(sent[0], ("/api/register", {"session": "s-1", "kind": "claude", "name": "lyrics", "auto_name": "1"}))   # 先用資料夾名，標成自動取的，之後換成對話名稱
        self.assertEqual(sent[1][1]["role"], "我要做寫歌器")
        self.assertEqual(sent[1][1]["as"], "s-1")                          # 本人改自己的，不用使用者的身分

    def test_home_folder_keeps_default_name_and_uses_prompt(self):
        sent = self.run_register({"cwd": os.path.expanduser("~"), "prompt": "找一下八月的對話"})
        self.assertNotIn("name", sent[0][1])
        self.assertEqual(sent[1][1]["role"], "找一下八月的對話")

    def test_program_runs_are_not_registered(self):
        self.assertEqual(self.run_register({"cwd": "/work/x"}, env="sdk-cli"), [])


    def test_dispatcher_run_skips_the_room_hook(self):
        """背景 Claude 成員那一輪：訊息已經帶在 prompt 裡，hook 不再注入、也不登記。"""
        called = []
        with mock.patch.object(cli, "_quick", lambda *a: called.append(a)), mock.patch.dict(os.environ, {"ROOMS_DISPATCHED": "1"}), \
                mock.patch("sys.stdin", mock.Mock(read=lambda: '{"session_id": "s-1", "hook_event_name": "UserPromptSubmit"}')):
            cli.hook()
        self.assertEqual(called, [])

    def test_session_start_waits_for_the_room_like_stop(self):
        """剛 resume、還沒跑過一輪的對話：SessionStart 就掛上等待，不用等使用者先打字。"""
        for event in ("SessionStart", "Stop"):
            with mock.patch.object(cli, "rewake") as wait, \
                    mock.patch("sys.stdin", mock.Mock(read=lambda: '{"session_id": "s-1", "hook_event_name": "%s"}' % event)):
                cli.hook()
            wait.assert_called_once()
            self.assertEqual(wait.call_args.args[0], "s-1")



class RecordTurnTest(unittest.TestCase):
    def test_agent_last_words_and_user_reply_are_recorded_locally(self):
        # 做法點資料集的原料：agent 每一輪最後說的話、使用者下一次開口；房間叫醒那種不算使用者
        import tempfile
        from unittest import mock
        from rooms import cli
        d = tempfile.mkdtemp()
        tr = os.path.join(d, "t.jsonl")
        with open(tr, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "A 或 B？"}]}}) + "\n")
            fh.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "x"}]}}) + "\n")
        with mock.patch.dict(os.environ, {"ROOMS_DATA_DIR": d, "ROOMS_RECORD_TURNS": ""}):
            cli.record_turn({"prompt": "沒開就不記"}, "UserPromptSubmit", "s-1")
        self.assertFalse(os.path.exists(os.path.join(d, "turns")))
        with mock.patch.dict(os.environ, {"ROOMS_DATA_DIR": d, "ROOMS_RECORD_TURNS": "1"}):
            cli.record_turn({"transcript_path": tr}, "Stop", "s-1")
            cli.record_turn({"prompt": "選 B"}, "UserPromptSubmit", "s-1")
            cli.record_turn({"prompt": "<task-notification>房間</task-notification>"}, "UserPromptSubmit", "s-1")
            cli.record_turn({"prompt": "<cross-session-message from=\"x\">使用者說做吧</cross-session-message>"},
                            "UserPromptSubmit", "s-1")
        files = os.listdir(os.path.join(d, "turns"))
        rows = [json.loads(l) for l in open(os.path.join(d, "turns", files[0]), encoding="utf-8")]
        self.assertEqual([(r["who"], r["text"]) for r in rows], [("agent", "A 或 B？"), ("user", "選 B")])
        self.assertEqual(oct(os.stat(os.path.join(d, "turns", files[0])).st_mode & 0o777), "0o600")


class SayFromStdinTest(unittest.TestCase):
    def test_dollar_amount_survives_when_read_from_stdin(self):
        # 雙引號裡的 $1 會被 shell 換掉（$13.10 變 3.10）；say - 從 stdin 讀，字原封不動
        import io, subprocess
        from unittest import mock
        from rooms import cli
        got = subprocess.run(["bash", "-c", "cat <<'EOF'\n餘額是 $13.10，`date` 不跑\nEOF"], capture_output=True, text=True).stdout
        sent = {}
        def fake_call(method, path, actor=None, **kw):
            sent.update(kw); return {}
        with mock.patch.object(cli, "call", side_effect=fake_call), mock.patch.object(cli, "show"), \
                mock.patch.object(cli.sys, "stdin", io.StringIO(got)):
            cli.main(["say", "-", "--session", "s-1", "--room", "R1"])
        self.assertEqual(sent["text"], "餘額是 $13.10，`date` 不跑")

    def test_every_text_argument_takes_dash(self):
        # 派工、role、--note、--quote…都一樣：寫 - 就從 stdin 讀（之前只有 say 支援，spawn 寫 - 送出去的就是一個「-」）
        import argparse, io
        from unittest import mock
        from rooms import cli
        for key in cli.TEXT_ARGS:
            a = argparse.Namespace(**{key: "-"})
            with mock.patch.object(cli.sys, "stdin", io.StringIO("派工內容 $5\n")):
                cli.stdin_text(a)
            self.assertEqual(getattr(a, key), "派工內容 $5")

    def test_dash_without_input_stops_instead_of_sending(self):
        import argparse, io
        from unittest import mock
        from rooms import cli
        with mock.patch.object(cli.sys, "stdin", io.StringIO("")), self.assertRaises(SystemExit):
            cli.stdin_text(argparse.Namespace(text="-"))
        with mock.patch.object(cli.sys, "stdin", io.StringIO("x")), self.assertRaises(SystemExit):
            cli.stdin_text(argparse.Namespace(text="-", note="-"))

if __name__ == "__main__":
    unittest.main()


class RewakeWindowClosedTest(unittest.TestCase):
    """視窗關了，背景等房間的 hook 不能一直讓他顯示線上，也不能把訊息收走（Claude 已經不在，收了就送丟）。"""

    def test_closed_window_reports_gone_and_leaves_messages(self):
        calls = []
        def fake_call(method, path, **kw):
            calls.append((method, path, kw))
            return {"room_id": "R1", "events": [{"room_id": "R1", "seq": 3, "type": "post", "from": "x", "text": "hi"}]}
        with _tmp.TemporaryDirectory() as d, mock.patch("tempfile.gettempdir", return_value=d), \
                mock.patch.object(cli, "call", side_effect=fake_call), \
                mock.patch.object(cli, "claude_parent", return_value=(123, "1")), \
                mock.patch.object(cli, "proc_alive", side_effect=[True, False]), \
                mock.patch("os._exit", side_effect=SystemExit(0)), mock.patch("signal.signal"):
            with self.assertRaises(SystemExit) as cm:
                cli.rewake("s1")
        self.assertEqual(cm.exception.code, 0)                          # 不是 exit 2：沒有叫醒誰
        self.assertIn(("POST", "/api/touch", {"session": "s1", "gone": "1"}), calls)
        self.assertFalse([c for c in calls if c[1] == "/api/ack"])     # 訊息留著

    def test_core_touch_gone_clears_online(self):
        from rooms.core import Core
        with _tmp.TemporaryDirectory() as d:
            core = Core(d)
            core.register("s1", "claude", "x")
            core.touch("s1")
            self.assertTrue(core._online(core.state["agents"]["s1"]))
            core.touch("s1", gone=True)
            self.assertFalse(core._online(core.state["agents"]["s1"]))
