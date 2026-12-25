"""隔離開法（spawn／adopt --isolated、room isolate-hooks）：成員只吃工作資料夾的設定。"""
import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from rooms import cli, dispatch, isolate, paths, pick
from tests import test_worktree
from tests.platforms import OSES, simulate

PLAIN = ["--setting-sources", "project,local", "--strict-mcp-config"]


def has(args, part):
    return any(args[i:i + len(part)] == part for i in range(len(args)))


class IsolateTest(test_worktree.WorktreeBase):
    def setUp(self):
        super().setUp()
        self.win = None
        for p in (mock.patch.object(paths, "windows_home", lambda: self.win), mock.patch.object(dispatch, "claude_homes", lambda: [str(self.tmp / "acct")])):
            p.start()
            self.addCleanup(p.stop)
        self.work = self.tmp / "work dir"
        self.work.mkdir()

    def member(self, session):
        return dispatch.claude_member(session)

    def convo(self, session, cwd):
        folder = self.tmp / "acct" / "projects" / "-w"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{session}.jsonl").write_text(json.dumps({"type": "user", "cwd": str(cwd)}) + "\n")

    def adopt(self, *extra):
        return self.room_cmd("adopt", "s-old", "--account", "c2", "--name", "舊人", *extra)

    def install(self, folder, actor="s-host"):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(["isolate-hooks", str(folder), "--session", actor])
        return out.getvalue()

    # 開關 ─────────────────────────────

    def test_spawn_records_the_setting_and_defaults_to_off(self):
        self.assertIs(self.member(self.spawn("甲", cwd=self.work)["spawned"])["isolated"], False)
        got = self.spawn("乙", "--isolated", cwd=self.work)
        self.assertIs(self.member(got["spawned"])["isolated"], True)
        self.assertIn("--setting-sources project,local --strict-mcp-config", got["attach"])

    def test_adopt_switches_and_otherwise_keeps_the_setting(self):
        self.convo("s-old", self.work)
        for extra, want in (((), False), (("--isolated",), True), ((), True), (("--no-isolated",), False), ((), False)):
            self.adopt(*extra)
            self.assertIs(self.member("s-old")["isolated"], want, extra)

    def test_changing_the_model_keeps_it(self):
        self.convo("s-old", self.work)
        self.adopt("--isolated")
        self.room_cmd("model", "舊人", "haiku")
        self.assertEqual((self.member("s-old")["isolated"], self.member("s-old")["model"]), (True, "haiku"))

    def test_codex_accounts_are_refused(self):
        with mock.patch.object(dispatch, "NAMES", {"/x": "cx"}), mock.patch.object(dispatch, "spawn", side_effect=AssertionError("不該開")):
            self.assertIn("--isolated", self.refused("spawn", "工人", "開工", "--role", "r", "--account", "cx", "--cwd", str(self.work), "--isolated"))
            self.assertIn("--isolated", self.refused("adopt", "t-1", "--account", "cx", "--name", "x", "--isolated"))

    # 提醒 ─────────────────────────────

    def test_folder_under_home_is_warned_about_but_still_opens(self):
        inside = self.home / "proj"
        inside.mkdir()
        self.install(inside)
        got = self.spawn("甲", "--isolated", cwd=inside)
        self.assertEqual(len([n for n in got["notes"] if "家目錄" in n]), 1)
        self.assertTrue(self.member(got["spawned"])["isolated"])
        self.assertFalse(any("家目錄" in n for n in self.spawn("乙", cwd=inside)["notes"]))      # 沒隔離：不用提醒
        self.convo("s-old", inside)
        self.assertIn("家目錄", self.adopt("--isolated")["notes"][0])
        self.assertNotIn("notes", self.adopt("--no-isolated"))

    def test_home_check_goes_by_real_folders_on_every_system(self):
        inside = self.home / "a"
        inside.mkdir()
        beside = self.tmp / "home2"                              # 名字開頭一樣，但不在裡面
        beside.mkdir()
        link = self.tmp / "link"
        link.symlink_to(inside, target_is_directory=True)
        for name in OSES:
            with self.subTest(name), simulate(name), mock.patch.object(isolate, "missing_hooks", return_value=[]):
                self.assertEqual([bool(isolate.warnings(str(p))) for p in (self.home, inside, link, beside, self.work)],
                                 [True, True, True, False, False])
        self.win = self.work                                     # WSL：Windows 的使用者資料夾也有 .claude
        with mock.patch.object(isolate, "missing_hooks", return_value=[]):
            self.assertTrue(isolate.warnings(str(self.work)))

    def test_missing_room_hooks_are_pointed_out(self):
        self.assertIn("isolate-hooks", self.spawn("甲", "--isolated", cwd=self.work)["notes"][0])
        self.install(self.work)
        self.assertEqual(self.spawn("乙", "--isolated", cwd=self.work)["notes"], [])

    # 真的帶到 claude ─────────────────────

    def turn(self, session):
        """跑一輪，回 (參數, 環境變數)。"""
        seen, fake = self.tmp / "seen.json", self.tmp / "fake-claude"
        fake.write_text(f"#!{sys.executable}\nimport json, os, sys\nsys.stdin.readline()\n"
                        f"json.dump([sys.argv[1:], dict(os.environ)], open({str(seen)!r}, 'w'))\n"
                        "print(json.dumps({'type': 'result', 'is_error': False, 'result': '好'}))\n", encoding="utf-8")
        fake.chmod(0o755)
        with mock.patch.object(dispatch, "CLAUDE_BIN", str(fake)), mock.patch.object(dispatch, "call", return_value={}), \
                mock.patch.object(dispatch, "render_claude", return_value="新訊息"):
            dispatch.HeadlessClaudeWorker(session).turn(self.room, [{"seq": 1}])
        return json.loads(seen.read_text())

    def test_background_turn(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("CLAUDE_CODE_DISABLE_AUTO_MEMORY", None)
            args, env = self.turn(self.spawn("甲", cwd=self.work)["spawned"])
            self.assertNotIn("--setting-sources", args)
            self.assertNotIn("--strict-mcp-config", args)
            self.assertNotIn("CLAUDE_CODE_DISABLE_AUTO_MEMORY", env)
            session = self.spawn("乙", "--isolated", cwd=self.work)["spawned"]
            args, env = self.turn(session)
        self.assertTrue(has(args, PLAIN), args)
        self.assertNotIn("--mcp-config", args)                   # 沒有 .mcp.json 就不帶
        self.assertEqual(env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"], "1")
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(self.tmp / "acct"))      # 帳號照舊
        (self.work / ".mcp.json").write_text("{}")
        self.assertTrue(has(self.turn(session)[0], ["--mcp-config", str(self.work / ".mcp.json"), "--strict-mcp-config"]))

    def script(self, session, cwd):
        with mock.patch.object(dispatch, "launch_window", return_value=None) as launch, mock.patch.dict(os.environ, {"ROOMS_PTY_SHELL": "off"}):
            dispatch.open_claude(session, "x", str(cwd), "auto", str(self.tmp / "acct"), prompt="你好")
        return Path(launch.call_args[0][0]).read_text(encoding="utf-8")

    def test_reopened_window(self):
        plain = self.spawn("甲", cwd=self.work)["spawned"]
        self.assertNotIn("--setting-sources", self.script(plain, self.work))
        self.assertNotIn("AUTO_MEMORY", self.script(plain, self.work))
        session = self.spawn("乙", "--isolated", cwd=self.work)["spawned"]
        (self.work / ".mcp.json").write_text("{}")
        script = self.script(session, self.work)
        self.assertIn("export CLAUDE_CODE_DISABLE_AUTO_MEMORY=1\n", script)
        args = shlex.split(script.splitlines()[-1])
        self.assertTrue(has(args, ["--mcp-config", str(self.work / ".mcp.json"), "--strict-mcp-config"]), args)
        self.assertEqual(args[-1], "你好")
        subprocess.run(["bash", "-n"], input=script, text=True, check=True)

    def test_room_pick(self):
        session = self.spawn("甲", "--isolated", cwd=self.work)["spawned"]
        self.convo(session, self.work)
        path, ran, here = self.tmp / "acct" / "projects" / "-w" / f"{session}.jsonl", [], os.getcwd()
        self.addCleanup(os.chdir, here)
        with mock.patch.object(dispatch, "claude_alive", return_value=False), mock.patch.dict(os.environ, {"ROOMS_PTY_SHELL": "off"}):
            pick.resume({"session": session, "path": str(path), "cwd": str(self.work)}, str(self.tmp / "acct"),
                        execute=lambda *a: ran.append(a), out=lambda text: None)
        self.assertTrue(has(ran[0][1], PLAIN), ran)
        self.assertEqual(ran[0][2]["CLAUDE_CODE_DISABLE_AUTO_MEMORY"], "1")

    def test_context_limit_comes_from_the_working_folder(self):
        session = self.spawn("甲", "--isolated", cwd=self.work)["spawned"]
        self.convo(session, self.work)
        path = self.tmp / "acct" / "projects" / "-w" / f"{session}.jsonl"
        path.write_text(json.dumps({"type": "assistant", "message": {"model": "m", "usage": {"input_tokens": 1000}}}) + "\n")
        (self.tmp / "acct" / "settings.json").write_text('{"autoCompactWindow": 1000000}')
        window = lambda: dispatch.context_usage(session, "claude", {"mode": "auto"})["window"]
        self.assertEqual(window(), dispatch.DEFAULT_WINDOW)
        (self.work / ".claude").mkdir()
        (self.work / ".claude" / "settings.json").write_text('{"autoCompactWindow": 400000}')
        self.assertEqual(window(), 400000)

    # room isolate-hooks ─────────────────

    def test_hooks_are_merged_not_replaced(self):
        path = self.work / ".claude" / "settings.json"
        path.parent.mkdir()
        mine = {"matcher": "Bash", "hooks": [{"type": "command", "command": "my-check"}]}
        before = {"model": "haiku", "hooks": {"PreToolUse": [mine], "Notification": [{"hooks": [{"type": "command", "command": "ding"}]}]}}
        path.write_text(json.dumps(before), encoding="utf-8")
        self.install(self.work)
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual((data["model"], data["hooks"]["Notification"]), ("haiku", before["hooks"]["Notification"]))
        self.assertEqual(data["hooks"]["PreToolUse"][0], mine)                  # 有條件的那組不動，另開一組對所有工具都跑
        self.assertNotIn("matcher", data["hooks"]["PreToolUse"][1])
        for event, extra in isolate.EVENTS.items():
            self.assertEqual(data["hooks"][event][-1]["hooks"][-1], {"type": "command", "command": isolate.command(), **extra})
        self.assertEqual(json.loads(Path(str(path) + ".bak").read_text()), before)
        text = path.read_text(encoding="utf-8")
        self.install(self.work)                                                 # 重跑不重複加
        self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_unreadable_settings_are_left_alone(self):
        path = self.work / ".claude" / "settings.json"
        path.parent.mkdir()
        for bad in ("{壞掉", "[]", '{"hooks": []}'):
            path.write_text(bad, encoding="utf-8")
            with self.assertRaises(SystemExit):
                self.install(self.work)
            self.assertEqual(path.read_text(encoding="utf-8"), bad)
        with self.assertRaises(SystemExit):
            self.install(self.tmp / "沒有這個")

    def test_roles_that_may_not_edit_cannot_write_hooks(self):
        with mock.patch.object(cli, "require_perm", side_effect=SystemExit("不准")) as asked, self.assertRaises(SystemExit):
            self.install(self.work)
        asked.assert_called_once_with("s-host", "edit")
        self.assertFalse((self.work / ".claude").exists())

    def test_command_survives_spaces_in_the_path(self):
        with mock.patch.object(isolate, "ROOT", Path("/Users/me/my tools/agent-rooms")):
            self.assertEqual(shlex.split(isolate.command()), ["/Users/me/my tools/agent-rooms/bin/room", "hook"])


class InstallerTest(unittest.TestCase):
    """contrib/add-room-hooks.py 改用同一份 hook 內容，裝到使用者層的結果不變。"""

    def test_user_level_install_still_works(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            settings = Path(d, ".claude", "settings.json")
            settings.parent.mkdir()
            settings.write_text("{}")
            env = {**os.environ, "HOME": d, "ROOMS_WINDOWS_HOME": str(Path(d, "no-windows"))}
            for _ in range(2):
                subprocess.run([sys.executable, str(isolate.ROOT / "contrib" / "add-room-hooks.py")], env=env, check=True, capture_output=True)
            hooks = json.loads(settings.read_text())["hooks"]
        self.assertEqual({e: [len(g["hooks"]) for g in groups] for e, groups in hooks.items()}, {e: [1] for e in isolate.EVENTS})
        self.assertTrue(hooks["Stop"][0]["hooks"][0]["asyncRewake"])


if __name__ == "__main__":
    unittest.main()
