"""成員這一輪在做什麼（rooms/doing.py）：讀 Claude 的 transcript、Codex 的 rollout，只給正在跑的那一輪。"""
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from rooms import dispatch, doing, tool_proxy, windows


def user(text, prompt="p1", **more):
    return {"type": "user", "promptId": prompt, "message": {"content": text}, **more}


def result(use, prompt="p1", bad=False):
    return {"type": "user", "promptId": prompt, "message": {"content": [{"type": "tool_result", "tool_use_id": use, "is_error": bad, "content": "輸出"}]}}


def said(*blocks, stop="tool_use", **more):
    return {"type": "assistant", "message": {"stop_reason": stop, "content": list(blocks)}, **more}


def use(uid, name, **given):
    return {"type": "tool_use", "id": uid, "name": name, "input": given}


def text(words):
    return {"type": "text", "text": words}


def event(kind, **p):
    return {"type": "event_msg", "payload": {"type": kind, **p}}


def item(what, **p):
    return event("item_completed", item={"type": what, **p})


def reply(kind, **p):
    return {"type": "response_item", "payload": {"type": kind, **p}}


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "x.jsonl")
        doing._paths.clear(), doing._cache.clear(), getattr(doing, "_usual", {}).clear()

    def read(self, rows, kind="claude", tail=""):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows) + tail)
        doing._paths["s"] = (time.time(), (self.path, kind))
        doing._cache.clear(), getattr(doing, "_usual", {}).clear()
        return doing.doing("s")

    def brief(self, got):
        return [(s["kind"], s["name"], s["text"], s["state"]) for s in got["steps"]]


class ClaudeTest(Base):
    OLD = [user("上一題", "p0"), said(use("a", "Bash", command="上一輪的"),), result("a", "p0"), said(text("上一題的答案"), stop="end_turn"),
           {"type": "system", "subtype": "turn_duration"}]

    def test_only_this_turn_in_order_with_state(self):
        got = self.read(self.OLD + [
            user("這一題"), said({"type": "thinking", "thinking": ""}), said({"type": "thinking", "thinking": "先看\n檔案"}), said(text("我先看一下。")),
            said(use("b", "Read", file_path="/x/a.py")), result("b"), said(use("c", "Bash", command="false")), result("c", bad=True),
            {"type": "attachment", "attachment": {"type": "hook_additional_context"}},
            user("技能說明", isMeta=True), said(use("side", "Bash", command="子代理的"), isSidechain=True),
            said(use("d", "Bash", command="pytest -q\n  tests", description="跑測試"))])
        self.assertEqual(self.brief(got), [("think", "", "先看 檔案", "done"), ("text", "", "我先看一下。", "done"),
                                           ("tool", "Read", "/x/a.py", "done"), ("tool", "Bash", "false", "bad"), ("tool", "Bash", "pytest -q tests", "run")])
        self.assertEqual((got["running"], got["skipped"], got["partial"]), (True, 0, False))

    def test_finished_turn_shows_nothing(self):
        self.assertEqual(self.read(self.OLD)["steps"], [])
        headless = self.read([user("題"), said(use("a", "Bash", command="x")), result("a"), said(text("答完"), stop="end_turn")])   # 背景跑的沒有 turn_duration
        self.assertEqual((headless["running"], headless["steps"]), (False, []))
        started = self.read(self.OLD + [user("這一題")])                                  # 剛開始、還沒動作：不拿上一輪的充數
        self.assertEqual((started["running"], started["steps"]), (True, []))

    def test_half_written_last_line_and_old_records_without_prompt_id(self):
        rows = [user("上一題", None), said(use("a", "Bash", command="舊")), user("這一題", None), said(use("b", "Grep", pattern="abc"))]
        self.assertEqual(self.brief(self.read(rows, tail='{"type":"assistant","mess')), [("tool", "Grep", "abc", "run")])

    def test_long_turn_is_capped_and_says_so(self):
        steps = [r for i in range(200) for r in (said(use(f"u{i}", "Bash", command="字" * 900 + str(i))), result(f"u{i}"))]
        got = self.read([user("題")] + steps)
        self.assertEqual((len(got["steps"]), got["skipped"], got["partial"]), (doing.SHOW, 200 - doing.SHOW, False))
        self.assertLessEqual(max(len(s["text"]) for s in got["steps"]), doing.CLIP + 1)
        with mock.patch.object(doing, "READ_LIMIT", 60_000), mock.patch.object(doing.lines_back, "__defaults__", (60_000,)):
            got = self.read([user("題")] + steps)
        self.assertTrue(got["partial"] and got["steps"])

    def test_arguments_without_a_main_field(self):
        got = self.read([user("題"), said(use("a", "mcp__x__y", session="s-1", limit=3), use("b", "TodoWrite"))])
        self.assertEqual([s["text"] for s in got["steps"]], ['{"limit": 3}', ""])


class LinesBackTest(Base):
    def test_same_lines_as_reading_forward(self):
        lines = [b"a" * n for n in (0, 1, 7, 8, 9, 40, 3)] + ["中文字".encode() * 9, b"", b"end"]
        for ending in (b"", b"\n"):
            with open(self.path, "wb") as fh:
                fh.write(b"\n".join(lines) + ending)
            for block in (1, 3, 8, 1000):
                with mock.patch.object(doing, "BLOCK", block):
                    got = list(doing.lines_back(self.path))
                self.assertEqual([x for x in got[::-1] if x], [x for x in lines if x], (ending, block))


class CodexTest(Base):
    def test_only_this_turn_with_the_running_command(self):
        got = self.read([
            event("task_started", turn_id="t0"), item("CommandExecution", command=["bash", "-lc", "上一輪"], status="completed"), event("task_complete", turn_id="t0"),
            event("task_started", turn_id="t1"), item("UserMessage", content=[{"type": "text", "text": "題目"}]),
            item("Reasoning", summary_text=["**先看檔案**"]), item("Reasoning", summary_text=[]),
            reply("message", role="assistant", content=[{"type": "output_text", "text": "我先看。"}]), item("AgentMessage", content=[{"type": "Text", "text": "我先看。"}]),
            reply("custom_tool_call", name="exec", call_id="c1", input="text(await tools.exec_command({cmd:`ls`}))"),
            item("CommandExecution", command=["/bin/bash", "-lc", "ls\n-la"], status="completed", exit_code=0), reply("custom_tool_call_output", call_id="c1", output=[]),
            item("CommandExecution", command=["/bin/bash", "-lc", "false"], status="failed", exit_code=1),
            item("McpToolCall", server="agent-rooms", tool="room_read", arguments={"session": "s", "limit": 4}, status="completed"),
            item("FileChange", changes={"/x/a.py": {}, "/x/b.py": {}}), item("ImageView", path="file:///tmp/a.jpg"),
            item("Extension", kind="web.search", query="", results=[{"title": "某頁"}]),
            reply("custom_tool_call", name="exec", call_id="c2", input="const r = await tools.exec_command({cmd: \"pytest -q\", yield_time_ms: 1000})")], "codex")
        self.assertEqual(self.brief(got), [
            ("think", "", "先看檔案", "done"), ("text", "", "我先看。", "done"), ("tool", "Shell", "ls -la", "done"), ("tool", "Shell", "false", "bad"),
            ("tool", "agent-rooms.room_read", '{"limit": 4}', "done"), ("tool", "Edit", "/x/a.py、/x/b.py", "done"), ("tool", "ViewImage", "/tmp/a.jpg", "done"),
            ("tool", "web.search", "某頁", "done"), ("tool", "Shell", "pytest -q", "run")])

    def test_finished_or_interrupted_turn_shows_nothing(self):
        for end in ("task_complete", "turn_aborted"):
            got = self.read([event("task_started"), item("CommandExecution", command=["ls"]), event(end)], "codex")
            self.assertEqual((got["running"], got["steps"]), (False, []))

    def test_old_rollout_without_items(self):
        got = self.read([event("task_started"), reply("function_call", name="shell", call_id="1", arguments='{"command": "ls"}'), reply("function_call_output", call_id="1"),
                         reply("message", role="assistant", content=[{"type": "output_text", "text": "看完了"}]),
                         reply("function_call", name="wait", call_id="2", arguments="{}")], "codex")
        self.assertEqual(self.brief(got), [("tool", "shell", "ls", "done"), ("text", "", "看完了", "done"), ("tool", "wait", "", "run")])


class BusyTest(Base):
    """「正在做…」：此刻是不是在跑，不管誰叫醒的。"""

    def busy(self, rows, kind="claude", status="busy"):
        self.read(rows, kind)
        with mock.patch.object(windows, "claude_status", return_value=status):
            return doing.busy("s")["running"]

    MID = [user("房間叫醒的"), said(use("a", "Bash", command="ls"))]

    def test_speech_is_separate_from_tools_and_private_blocks(self):
        self.busy([user("題"), said(text("第一段")), said(text("子代理"), parent_tool_use_id="p"),
                   said({"type": "thinking", "thinking": "思考"}), said(use("a", "Bash", command="ls")),
                   result("a"), said(text("第二段"))])
        with mock.patch.object(windows, "claude_status", return_value="busy"):
            busy = doing.busy("s")
        proxy = tool_proxy._public_helper("/local/busy", busy)
        self.assertEqual([p["text"] for p in proxy["speech"]], ["第一段", "第二段"])
        self.assertEqual([s["name"] for s in doing.tools("s")["steps"]], ["Bash"])
        self.assertNotIn("speech", doing.tools("s"))

    def test_codex_speech_is_not_duplicated_or_evicted_by_tools(self):
        self.read([event("task_started"), reply("message", role="assistant", content=[{"text": "開始"}]),
                   item("AgentMessage", content=[{"text": "開始"}])] +
                  [item("CommandExecution", command=["ls"]) for _ in range(doing.SHOW)] +
                  [item("AgentMessage", content=[{"text": "下一段"}])], "codex")
        with mock.patch.object(doing, "rows_of", side_effect=AssertionError("紀錄沒變不重讀")):
            self.assertEqual([p["text"] for p in doing.busy("s")["speech"]], ["開始", "下一段"])
            tools = doing.tools("s")
            self.assertEqual((len(tools["steps"]), tools["skipped"]), (doing.SHOW, 0))

    def test_claude_goes_by_its_own_status(self):
        self.assertTrue(self.busy(self.MID))
        for status in ("idle", "shell", None):                 # 被按掉、只剩背景指令、視窗關了：紀錄檔看起來都還在跑
            self.assertTrue(self.read(self.MID)["running"])
            self.assertFalse(self.busy(self.MID, status=status), status)

    def test_old_claude_without_status_uses_the_record(self):
        self.assertTrue(self.busy(self.MID, status=""))
        self.assertFalse(self.busy(ClaudeTest.OLD, status=""))

    def test_status_needs_a_living_program(self):
        folder = os.path.join(self._tmp.name, "sessions")
        os.makedirs(folder)
        with open(os.path.join(folder, "1.json"), "w") as fh:
            json.dump({"pid": os.getpid(), "sessionId": "s", "status": "busy"}, fh)
        self.assertEqual(windows.claude_status([self._tmp.name], "s"), "busy")
        self.assertIsNone(windows.claude_status([self._tmp.name], "別的"))
        with mock.patch.object(windows.procs, "alive", return_value=False):
            self.assertIsNone(windows.claude_status([self._tmp.name], "s"))

    def test_codex_from_start_to_end(self):
        self.assertTrue(self.busy([event("task_complete"), event("task_started"), item("CommandExecution", command=["ls"])], "codex"))
        for end in ("task_complete", "turn_aborted"):
            self.assertFalse(self.busy([event("task_started"), event(end)], "codex"), end)

    def test_codex_that_died_mid_turn_is_not_busy(self):
        self.read([event("task_started")], "codex")
        os.utime(self.path, (time.time() - 600,) * 2)
        for pids, want in (([], False), ([12], True)):         # 安靜很久：還有程式開著紀錄檔才算（長指令）
            doing._held.clear()
            with mock.patch("rooms.procs.holding", return_value=pids):
                self.assertEqual(doing.busy("s")["running"], want)

    def test_phone_gets_only_what_the_page_uses(self):
        self.assertTrue(tool_proxy._helper_allowed("GET", "/local/busy?session=abc-1"))
        self.assertFalse(tool_proxy._helper_allowed("GET", "/local/busy?session=../x"))
        self.assertEqual(tool_proxy._public_helper("/local/busy?session=a", {"running": True, "path": "/home/x"}), {"running": True})
        got = tool_proxy._redact(tool_proxy._public_helper("/local/busy?session=a", {"running": True, "now": {
            "name": "Bash", "text": "curl -H 'Authorization: Bearer abcdef'", "since": 5.0, "ran": 3.0, "usual": 9.0, "path": "/home/x"}}))
        self.assertEqual((set(got["now"]), got["now"]["ran"], "abcdef" in got["now"]["text"]), ({"name", "text", "since", "ran", "usual"}, 3.0, False))
        with self.assertRaises(ValueError):
            doing.busy("../x")


def at(seconds, row):
    """在一輪開始後第幾秒寫進紀錄檔。"""
    return {**row, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(T0 + seconds)) + ".500Z"}


def ran(cmd, start, end):
    return event("item_completed", started_at_ms=(T0 + start) * 1000, completed_at_ms=(T0 + end) * 1000,
                 item={"type": "CommandExecution", "command": ["/bin/bash", "-lc", cmd], "status": "completed", "exit_code": 0})


T0 = 1_800_000_000


class NowTest(Base):
    """手上正在跑哪條指令、什麼時候開始、平常要多久。"""

    def now(self, rows, kind="claude", after=130):
        self.read(rows, kind)
        with mock.patch.object(windows, "claude_status", return_value="busy"), mock.patch.object(doing.time, "time", return_value=T0 + after + .5):
            doing._paths["s"] = (time.time(), (self.path, kind))
            return doing.busy("s").get("now")

    def test_full_text_keeps_lines_and_start_time(self):
        cmd = "cd /x && python3 - <<'E'\n" + "print('一二三')\n" * 60 + "E"
        got = self.read([user("題"), at(3, said(use("a", "Bash", command=cmd))), result("a"), said(text("短的"))])["steps"]
        self.assertEqual((got[0]["full"], got[0]["since"]), (cmd, T0 + 3.5))
        self.assertLessEqual(len(got[0]["text"]), doing.CLIP + 1)
        self.assertNotIn("\n", got[0]["text"])
        self.assertFalse({"full", "since"} & set(got[1]))                          # 短版就是全文：不重複帶
        huge = self.read([user("題"), said(use("a", "Bash", command="字" * (doing.FULL + 7)))])["steps"][0]["full"]
        self.assertTrue(huge.startswith("字" * doing.FULL + "…") and "7" in huge)       # 有截就說截了多少

    def test_claude_running_command(self):
        rows = [user("題"), at(0, said(use("a", "Bash", command="cd /very/long/path && pytest -q\n  tests"))), at(5, said(use("b", "Read", file_path="/x")))]
        self.assertEqual(self.now(rows), {"name": "Bash", "text": "pytest -q tests", "since": T0 + .5, "ran": 130.0})
        self.assertEqual(self.now(rows + [result("a")])["name"], "Read")
        self.assertIsNone(self.now(rows + [result("a"), result("b")]))              # 在想下一步
        self.assertEqual(self.now(rows, after=-9)["ran"], 0)

    def test_estimate_only_from_the_same_command(self):
        def before(cmd, took, n, **more):
            return [user("前一題", f"p{n}"), at(-1000 * n, said(use(f"o{n}", "Bash", command=cmd))),
                    at(-1000 * n + took, {**result(f"o{n}", f"p{n}"), **more}), {"type": "system", "subtype": "turn_duration"}]
        run = [user("題"), at(0, said(use("a", "Bash", command="cd /b && pytest -q tests 2>&1 | tail -5")))]
        old = before("cd /a; pytest -q tests", 100, 4) + before("pytest -q tests | tail -20", 300, 3) + before("pytest -q tests", 200, 2)
        self.assertEqual(self.now(old + run)["usual"], 200)
        self.assertNotIn("usual", self.now(before("pytest -q tests/a.py", 3, 2) + before("pytest -q", 900, 3) + run))      # 換了參數就不是同一條
        self.assertNotIn("usual", self.now(before("pytest -q tests", 120, 2, toolUseResult={"backgroundTaskId": "x"}) + run))   # 移到背景的不知道跑了多久

    def test_codex_running_command_and_estimate(self):
        call = lambda cid, code, sec: at(sec, reply("custom_tool_call", name="exec", call_id=cid, input=code))
        run = call("c2", r'text(await tools.exec_command({cmd:"cd /b && python3 -c \"print(1)\"", yield_time_ms:1000}))', 0)
        rows = [event("task_started"), ran('python3 -c "print(1)"', -50, -10), event("task_complete"), event("task_started"), run]
        self.assertEqual(self.now(rows, "codex"), {"name": "Shell", "text": 'python3 -c "print(1)"', "since": T0 + .5, "ran": 130.0, "usual": 40.0})

    def test_codex_waiting_shows_the_command_it_waits_for(self):
        out = lambda cid, words: reply("custom_tool_call_output", call_id=cid, output=[{"type": "input_text", "text": words}])
        wait = lambda cid, cell, sec: at(sec, reply("function_call", name="wait", call_id=cid, arguments=json.dumps({"cell_id": cell, "yield_time_ms": 40000})))
        start = [event("task_started"), item("AgentMessage", content=[{"text": "開始"}]),
                 at(0, reply("custom_tool_call", name="exec", call_id="c0", input="text(await tools.exec_command({cmd:`ls`}))")), out("c0", "Script completed\n"), ran("ls", 0, 0),
                 at(1, reply("custom_tool_call", name="exec", call_id="c1", input="text(await tools.exec_command({cmd:`make all`}))")), out("c1", "Script running with cell ID g4:1\nWall time 1 s")]
        want = {"name": "Shell", "text": "make all", "since": T0 + 1.5, "ran": 129.0}
        self.assertEqual(self.now(start, "codex"), want)                            # 先交回來了，還沒決定要不要等
        waiting = start + [wait("w1", "g4:1", 9)]
        self.assertEqual(self.now(waiting, "codex"), want)
        again = waiting + [out("w1", "Script running with cell ID g4:1\n"), wait("w2", "g4:1", 60)]
        self.assertEqual(self.now(again, "codex"), want)
        self.assertEqual([s["text"] for s in self.read(again, "codex")["steps"]], ["開始", "ls", "make all"])
        self.assertIsNone(self.now(again + [ran("make all", 1, 90), out("w2", "Script completed\n")], "codex"))
        self.assertIsNone(self.now(start + [ran("make all", 1, 90)], "codex"))         # 交回來之後自己跑完了
        self.assertEqual(self.now(start + [wait("w9", "g9:9", 9)], "codex")["name"], "wait")   # 找不到是哪一條：照實寫
        poll = [event("task_started"), at(1, reply("custom_tool_call", name="exec", call_id="c1", input="let r=await tools.exec_command({cmd:'make all'});text(r)")),
                out("c1", 'Script completed\n{"session_id":57227}'), at(9, reply("custom_tool_call", name="exec", call_id="c2", input="text(await tools.write_stdin({session_id:57227,chars:''}))"))]
        self.assertEqual(self.now(poll, "codex"), want)

    def test_unchanged_record_is_not_sent_again(self):
        got = self.read([user("題"), said(use("a", "Bash", command="ls"))])
        self.assertEqual(doing.doing("s", got["rev"]), {"same": True})
        self.assertEqual(doing.doing("s", "1-1")["steps"], got["steps"])


class FindTest(Base):
    def test_finds_either_vendor_and_rejects_paths(self):
        doing._paths.clear()
        with mock.patch.object(dispatch, "claude_transcript_path", return_value=None), mock.patch.object(dispatch, "codex_rollout", return_value=None):
            self.assertEqual(doing.doing("nobody"), {"found": False, "running": False, "steps": [], "skipped": 0, "partial": False})
        home = os.path.join(self._tmp.name, "codex", "sessions", "2026", "12", "23")
        os.makedirs(home)
        path = os.path.join(home, "rollout-2026-12-23-t-1.jsonl")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(event("task_started")) + "\n" + json.dumps(item("CommandExecution", command=["ls"])) + "\n")
        with mock.patch.object(dispatch, "ACCOUNTS", {os.path.join(self._tmp.name, "codex"): "x"}), \
                mock.patch.object(dispatch, "claude_transcript_path", return_value=None):
            self.assertEqual([s["text"] for s in doing.doing("t-1")["steps"]], ["ls"])
        for bad in ("", "../x", "*", "a/b"):
            with self.assertRaises(ValueError):
                doing.doing(bad)

    def test_phone_gets_it_through_the_proxy_without_secrets(self):
        self.assertTrue(tool_proxy._helper_allowed("GET", "/local/doing?session=abc-1"))
        for bad in ("/local/doing", "/local/doing?session=../x", "/local/doing?session=a&x=1", "/local/doing?session=a&have=../x", "/local/doing?session=a&have=1-2&x=1", "/local/busy?session=a&have=1-2"):
            self.assertFalse(tool_proxy._helper_allowed("GET", bad))
        self.assertTrue(tool_proxy._helper_allowed("GET", "/local/doing?session=abc-1&have=1f-2a"))
        self.assertEqual(tool_proxy._public_helper("/local/doing?session=a&have=1-2", {"same": True}), {"same": True, "steps": []})
        self.assertFalse(tool_proxy._helper_allowed("POST", "/local/doing"))
        got = tool_proxy._redact(tool_proxy._public_helper("/local/doing?session=a", {
            "found": True, "running": True, "skipped": 2, "partial": False, "path": "/home/x",
            "steps": [{"kind": "tool", "name": "Bash", "text": "curl -H 'Authorization: Bearer abcdef'", "state": "run", "raw": "x", "since": 5.0, "full": "\ncurl -H 'Authorization: Bearer abcdef'"}]}))
        self.assertEqual({k: v for k, v in got.items() if k != "steps"}, {"found": True, "running": True, "skipped": 2, "partial": False})
        self.assertEqual(set(got["steps"][0]), {"kind", "name", "text", "state", "full", "since"})
        self.assertNotIn("abcdef", got["steps"][0]["text"] + got["steps"][0]["full"])


if __name__ == "__main__":
    unittest.main()
