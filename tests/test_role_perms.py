import os
os.environ["ROOMS_JUDGE"] = "off"
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

from rooms import cli, dispatch, perms, server
from rooms.core import Core, RoomError, USER
from tests.test_delivery import LiveServer


class RolePermsCoreTest(unittest.TestCase):
    """常駐這個職位的權限：存在核心、只有使用者能改、跟著職位走（不看坐在上面的是哪個對話）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.core = Core(self._tmp.name)
        for sid, name in (("res", "管家"), ("mnt", "修房"), ("host", "主持"), ("new", "新人")):
            self.core.register(sid, "claude", name)
        self.core.set_global(USER, "res", "resident")
        self.core.set_global(USER, "mnt", "maintainer")
        self.room = self.core.create_room(USER, "專案甲", "host")["room_id"]
        self.core.move(USER, "host", self.room)
        self.desk = self.core.desk(USER, "res")["room_id"]

    def tearDown(self):
        self._tmp.cleanup()

    def test_defaults(self):
        self.assertEqual(self.core.role_perms(), {"resident": {"edit": False, "spawn": True, "cross_room": True, "commands": []}})
        self.assertEqual(self.core.overview(USER)["role_perms"]["resident"]["edit"], False)
        got = self.core.perms_for("res")
        self.assertEqual((got["kind"], got["title"], got["perms"]["edit"]), ("resident", "常駐", False))
        self.assertIsNone(self.core.perms_for("mnt")["perms"])          # 維修不受限
        self.assertIsNone(self.core.perms_for("host")["perms"])         # 一般成員不歸這套管
        self.assertIsNone(self.core.perms_for("nobody")["perms"])

    def test_each_switch_and_it_persists(self):
        for key in ("edit", "spawn", "cross_room"):
            before = self.core.role_perms()["resident"][key]
            got = self.core.set_role_perms(USER, "resident", {key: not before})
            self.assertEqual(got["perms"][key], not before)
            others = {k: v for k, v in got["perms"].items() if k not in (key, "commands")}
            self.assertEqual(others, {k: v for k, v in perms.DEFAULTS["resident"].items() if k != key})
            self.core.set_role_perms(USER, "resident", {key: before})
        self.core.set_role_perms(USER, "resident", {"edit": "on"})
        self.assertTrue(Core(self._tmp.name).role_perms()["resident"]["edit"])   # 存在核心狀態，重啟還在

    def test_allowed_command_runs_while_edit_is_off(self):
        tool = "/home/x/memtool/bin/memtool"
        with self.assertRaises(RoomError):
            self.core.set_role_perms(USER, "resident", {"commands": ["memtool"]})        # 只收完整路徑
        got = self.core.set_role_perms(USER, "resident", {"commands": [tool]})["perms"]
        self.assertEqual((got["edit"], got["commands"]), (False, [tool]))
        run = lambda cmd: perms.tool_verdict("Bash", {"command": cmd}, got)
        self.assertIsNone(run(f"MEM_HOME=/h {tool} beat <<'EOF'\n{{\"a\": 1}}\nEOF"))
        self.assertTrue(run("/tmp/memtool beat"))              # 同名別支不算
        self.assertTrue(run(f"{tool} beat > /etc/x"))        # 導向寫檔照擋
        self.assertTrue(run("touch /tmp/x"))                  # 其他寫檔照擋
        self.assertTrue(perms.tool_verdict("Bash", {"command": f"{tool} beat"}, dict(got, commands=[])))

    def test_only_the_user_can_change(self):
        for actor in ("res", "mnt", "host"):
            with self.assertRaises(RoomError) as got:
                self.core.set_role_perms(actor, "resident", {"edit": True})
            self.assertEqual(got.exception.status, 403)
        self.assertFalse(self.core.role_perms()["resident"]["edit"])
        with self.assertRaises(RoomError):
            self.core.set_role_perms(USER, "maintainer", {"edit": False})   # 維修沒有可以調的權限
        with self.assertRaises(RoomError):
            self.core.set_role_perms(USER, "resident", {"sudo": True})

    def test_role_perms_api_is_local_only(self):
        self.assertTrue("/api/role_perms".startswith(server.LOCAL_ONLY))
        self.assertFalse("/api/perms".startswith(server.LOCAL_ONLY))     # hook 在遠端機器上也要查得到

    def test_spawn_switch(self):
        self.core.register("s1", "claude", "工人一", spawned_by="res")    # 預設可以開成員
        self.core.set_role_perms(USER, "resident", {"spawn": False})
        with self.assertRaises(RoomError) as got:
            self.core.register("s2", "claude", "工人二", spawned_by="res")
        self.assertEqual(got.exception.status, 403)
        self.assertIn("role-perms resident --spawn on", str(got.exception))
        self.assertNotIn("s2", self.core.state["agents"])
        self.core.register("s3", "claude", "工人三", spawned_by="mnt")    # 維修不受影響
        self.core.register("s4", "claude", "工人四", spawned_by="host")
        self.core.register("s1", "claude", "工人一", spawned_by="res")    # 已經登記過的只是更新，不算開新成員

    def test_cross_room_switch(self):
        self.core.post("res", self.room, "專案甲進度如何？")              # 預設可以
        self.core.set_role_perms(USER, "resident", {"cross_room": False})
        with self.assertRaises(RoomError) as got:
            self.core.post("res", self.room, "再問一次")
        self.assertIn("專屬管道", str(got.exception))
        self.core.post("res", self.desk, "在自己的專屬管道照常講")
        self.core.post("mnt", self.room, "維修照常講")
        self.core.post("host", self.room, "主持照常講")

    def test_limits_follow_the_post_not_the_holder(self):
        """換人坐常駐：新的對話一上任就受同樣的限制，舊的卸任就不受限。"""
        self.core.set_role_perms(USER, "resident", {"spawn": False})
        self.core.set_global(USER, "res", "")
        self.core.set_global(USER, "new", "resident")
        self.assertFalse(self.core.perms_for("new")["perms"]["spawn"])
        self.assertIsNone(self.core.perms_for("res")["perms"])
        with self.assertRaises(RoomError):
            self.core.register("s5", "claude", "工人五", spawned_by="new")
        self.core.register("s6", "claude", "工人六", spawned_by="res")

    def test_role_title_in_the_refusal(self):
        self.core.set_role_title(USER, "resident", "總管")
        self.core.set_role_perms(USER, "resident", {"spawn": False})
        with self.assertRaises(RoomError) as got:
            self.core.register("s7", "claude", "x", spawned_by="res")
        self.assertIn("總管", str(got.exception))


class ToolVerdictTest(unittest.TestCase):
    LIMITED = {"edit": False, "spawn": True, "cross_room": True}

    def test_edit_tools(self):
        for tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
            self.assertTrue(perms.tool_verdict(tool, {"file_path": "/x"}, self.LIMITED))
            self.assertIsNone(perms.tool_verdict(tool, {"file_path": "/x"}, dict(self.LIMITED, edit=True)))
            self.assertIsNone(perms.tool_verdict(tool, {"file_path": "/x"}, None))     # 維修、一般成員
        for tool in ("Read", "Grep", "Glob", "WebFetch", "TodoWrite"):
            self.assertIsNone(perms.tool_verdict(tool, {}, self.LIMITED))

    def test_shell_goes_through_the_shell_rules(self):
        self.assertTrue(perms.tool_verdict("Bash", {"command": "echo x > f"}, self.LIMITED))
        self.assertIsNone(perms.tool_verdict("Bash", {"command": "grep -rn x ."}, self.LIMITED))
        self.assertIsNone(perms.tool_verdict("Bash", {"command": "echo x > f"}, None))


class ShellRulesTest(unittest.TestCase):
    BLOCK = [
        "echo x > f", "echo x >> f", "cat a > b 2>&1", "printf x >| f", "ls &> out.txt",
        "sed -i s/a/b/ f", "sed -i.bak 's/a/b/' f", "sed --in-place 's/a/b/' f", "sed 's/a/b/' f",
        "sed -n '1w out' f", "sed -n '1e rm x' f",
        "git commit -m x", "git push", "git add .", "git checkout -- f", "git reset --hard", "git stash",
        "git branch -D old", "git -c core.pager=x log", "git diff --output=f",
        "python3 -c 'open(\"f\",\"w\").write(\"x\")'", "python3 x.py", "node -e 'x'", "bash -c 'ls'", "sh x.sh",
        "rm -rf build", "mv a b", "cp a b", "mkdir d", "touch f", "chmod +x f", "ln -s a b", "tee f", "dd if=a of=b",
        "find . -name '*.tmp' -delete", "find . -exec rm {} ;", "sort -o out f", "uniq a b",
        "curl -X POST http://x", "curl -d a=b http://x", "curl -o f http://x", "curl -O http://x/f",
        "curl --data-binary @f http://x", "curl -sSo f http://x", "wget http://x",
        "echo $(rm x)", "ls `rm x`", "echo \"$(touch f)\"", "cat <(rm x)", "ls | xargs rm",
        "cd /x && rm f", "ls; rm f", "ls\nrm f", "echo \"<< X\"\nrm y\nX",
        "room say hi --user", "room say hi --us", "room say hi --session someone-else",
        "unknowncmd", "awk '{print > \"f\"}' a", "for f in *; do rm $f; done", "{ rm x; }", "sudo ls",
    ]
    ALLOW = [
        "room say hi --session me", "/home/u/agent-rooms/bin/room who --session me", "room read",
        "room say - --session me <<'EOF'\n$(rm x) > f 成本 $13.10 `x`\nEOF",
        "MSYS_NO_PATHCONV=1 wsl.exe -d Ubuntu -- /home/u/agent-rooms/bin/room read --session me",
        "grep -rn 'a > b' .", "cat f", "ls -la", "find . -name '*.py'", "rg foo src", "head -50 f", "tail -n 20 f",
        "sed -n 1,20p f", "sed -n '/start/,/end/p' f", "sed -n -e 5p -e 9p f",
        "git log --oneline -5", "git diff HEAD~1", "git status", "git show HEAD:x", "git -C /repo log",
        "git branch", "git branch -a", "git remote -v",
        "curl -s http://127.0.0.1:8775/api/overview", "curl -sS -X GET http://x", "curl -I http://x",
        "cat f | head -5 | wc -l", "ls 2>/dev/null", "grep x f 2>&1 | tail -3", "cd /x && git log", "wc -l < f",
        "ls | xargs grep -l foo", "TZ=Asia/Taipei date", "timeout 5 cat f", "", "echo hi",
    ]

    def test_block(self):
        for cmd in self.BLOCK:
            with self.subTest(cmd=cmd):
                ok, why = perms.shell_readonly(cmd, "me")
                self.assertFalse(ok)
                self.assertTrue(why)

    def test_allow(self):
        for cmd in self.ALLOW:
            with self.subTest(cmd=cmd):
                self.assertEqual(perms.shell_readonly(cmd, "me"), (True, ""))


class PreToolHookTest(unittest.TestCase):
    """Claude 的 PreToolUse：受限職位被擋下時回 deny，說明是職位權限、去哪裡改；其他人照常。"""

    def run_hook(self, tool, given, answer, env=None):
        asked = []

        def quick(method, path, params):
            asked.append(path)
            return answer
        payload = json.dumps({"session_id": "res", "hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": given})
        out = io.StringIO()
        with mock.patch.object(cli, "_quick", quick), mock.patch("sys.stdin", io.StringIO(payload)), \
                mock.patch.dict(os.environ, env or {}), redirect_stdout(out):
            cli.hook()
        text = out.getvalue().strip()
        return (json.loads(text) if text else None), asked

    RES = {"session": "res", "kind": "resident", "title": "常駐", "perms": {"edit": False, "spawn": True, "cross_room": True}}

    def test_resident_is_denied(self):
        got, _ = self.run_hook("Edit", {"file_path": "/x"}, self.RES)
        out = got["hookSpecificOutput"]
        self.assertEqual((out["hookEventName"], out["permissionDecision"]), ("PreToolUse", "deny"))
        self.assertIn("常駐權限", out["permissionDecisionReason"])
        self.assertIn("role-perms resident --edit on", out["permissionDecisionReason"])
        got, _ = self.run_hook("Bash", {"command": "git commit -m x"}, self.RES)
        self.assertEqual(got["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_background_runs_are_checked_too(self):
        got, _ = self.run_hook("Write", {"file_path": "/x"}, self.RES, {"ROOMS_DISPATCHED": "1"})
        self.assertEqual(got["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_maintainer_and_members_pass(self):
        for answer in ({"session": "res", "kind": "maintainer", "title": "維修", "perms": None},
                       {"session": "res", "kind": "", "title": "", "perms": None}, None):
            got, _ = self.run_hook("Edit", {"file_path": "/x"}, answer)
            self.assertIsNone(got)

    def test_switched_on_passes(self):
        got, _ = self.run_hook("Edit", {"file_path": "/x"}, dict(self.RES, perms=dict(self.RES["perms"], edit=True)))
        self.assertIsNone(got)

    def test_read_only_calls_do_not_ask_the_core(self):
        for tool, given in (("Read", {"file_path": "/x"}), ("Bash", {"command": "room read --session res"}),
                            ("Bash", {"command": "grep -rn x ."})):
            got, asked = self.run_hook(tool, given, self.RES)
            self.assertIsNone(got)
            self.assertEqual(asked, [])


class SpawnPrecheckTest(unittest.TestCase):
    def test_cli_stops_before_opening_a_conversation(self):
        answer = {"kind": "resident", "title": "常駐", "perms": {"edit": False, "spawn": False, "cross_room": True}}
        with mock.patch.object(cli, "call", return_value=answer), self.assertRaises(SystemExit) as got:
            cli.require_perm("res", "spawn")
        self.assertIn("開新成員", str(got.exception.code))
        with mock.patch.object(cli, "call", return_value={"kind": "", "perms": None}):
            cli.require_perm("someone", "spawn")

    def test_role_perms_command(self):
        sent = []
        def fake(method, path, actor=None, **p):
            sent.append((method, path, actor, p))
            return {"kind": "resident", "perms": {"edit": True, "spawn": True, "cross_room": False}} if method == "POST" \
                else {"resident": perms.DEFAULTS["resident"]}
        out = io.StringIO()
        with mock.patch.object(cli, "call", side_effect=fake), redirect_stdout(out):
            cli.main(["role-perms", "resident", "--edit", "on", "--cross-room", "off", "--user"])
            cli.main(["role-perms", "--user"])
        self.assertEqual(sent[0][:3], ("POST", "/api/role_perms", USER))
        self.assertEqual(sent[0][3], {"kind": "resident", "perms": {"edit": True, "cross_room": False}})
        self.assertEqual(sent[1][:2], ("GET", "/api/role_perms"))
        self.assertIn("允許改檔 關", out.getvalue())


class DispatchSandboxTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._p = mock.patch.object(dispatch, "PERMS_CACHE", os.path.join(self._tmp.name, "state", "edit-blocked.json"))
        self._p.start()

    def tearDown(self):
        self._p.stop()
        self._tmp.cleanup()

    def test_edit_blocked(self):
        with mock.patch.object(dispatch, "call", return_value={"perms": {"edit": False}}):
            self.assertTrue(dispatch.edit_blocked("res"))
        with mock.patch.object(dispatch, "call", return_value={"perms": {"edit": True}}):
            self.assertFalse(dispatch.edit_blocked("res"))
        with mock.patch.object(dispatch, "call", return_value={"perms": None}):
            self.assertFalse(dispatch.edit_blocked("mnt"))

    def test_core_down_uses_the_last_known_answer(self):
        down = mock.patch.object(dispatch, "call", side_effect=RuntimeError("down"))
        with mock.patch.object(dispatch, "call", return_value={"perms": {"edit": False}}):
            self.assertTrue(dispatch.edit_blocked("res"))
        with down:
            self.assertTrue(dispatch.edit_blocked("res"))          # 已知受限：核心斷線照樣唯讀
            self.assertFalse(dispatch.edit_blocked("member"))      # 從沒查到受限：照一般成員
        with open(dispatch.PERMS_CACHE, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {"res": True})         # 存在檔案：轉送程式重開也還在
        with mock.patch.object(dispatch, "call", return_value={"perms": {"edit": True}}):
            self.assertFalse(dispatch.edit_blocked("res"))         # 使用者打開改檔：查得到就跟著改
        with down:
            self.assertFalse(dispatch.edit_blocked("res"))
        with mock.patch.object(dispatch, "call", return_value={"perms": {"edit": False}}):
            dispatch.edit_blocked("res")
        with mock.patch.object(dispatch, "call", return_value={"perms": None}):
            self.assertFalse(dispatch.edit_blocked("res"))         # 卸任：回到一般成員
        with down:
            self.assertFalse(dispatch.edit_blocked("res"))


class ReadOnlyDeliveryTest(LiveServer):
    """Codex 常駐（職位不准改檔）怎麼收房間的訊息：只用唯讀的新一輪，不插進正在跑的那一輪，桌面版不送。"""

    def setUp(self):
        super().setUp()
        self._cache = tempfile.TemporaryDirectory()
        self._p = mock.patch.object(dispatch, "PERMS_CACHE", os.path.join(self._cache.name, "edit-blocked.json"))
        self._p.start()
        self.core.set_global(USER, "s-cx", "resident")
        self.desk = self.core.desk(USER, "s-cx")["room_id"]

    def tearDown(self):
        self._p.stop()
        self._cache.cleanup()
        super().tearDown()

    def deliver(self, status, where=("cli", "/sock", "測試帳號")):
        sent = []

        def adapter(kind, sock, request):
            if request["method"] == "thread/state":
                return {"threadRuntimeStatus": {"type": status}}, None
            sent.append(request)
            return {"turn": {"id": "t1"}}, None
        got = self.core.listen("s-cx", wait=0, triggers_only=True, consume=False)
        with mock.patch.object(dispatch, "locate", return_value=where), mock.patch.object(dispatch, "adapter", adapter), \
                mock.patch.object(dispatch.time, "sleep"), mock.patch.object(dispatch.Worker, "hold"), mock.patch.object(dispatch, "window_open", return_value=False), \
                mock.patch.object(dispatch, "user_active", return_value=0):
            w = dispatch.Worker("s-cx")
            w.deliver(got["room_id"], got["events"])
        return sent

    def test_no_steer_into_a_running_turn(self):
        self.core.post(USER, self.desk, "幫我看一下各房進度")
        self.assertEqual(self.deliver("active"), [])                       # 正在跑：不插話
        self.assertEqual(self.core.deliveries()[-1]["action"], "delayed")
        sent = self.deliver("idle")                                        # 跑完：唯讀的新一輪
        self.assertEqual(sent[0]["method"], "turn/start")
        self.assertEqual(sent[0]["params"]["sandbox"], "read-only")
        text = sent[0]["params"]["input"][0]["text"]
        self.assertIn("room_spawn", text)                                   # Codex 常駐拿到管理工具的說明
        self.assertIn("允許改檔 關", text)

    def test_members_still_get_steer(self):
        self.core.set_global(USER, "s-cx", "")
        self.core.post("s-claude", self.room, "@工人 順便看一下")
        sent = self.deliver("active")
        self.assertEqual(sent[0]["method"], "turn/steer")

    def test_edit_switched_on_steers_again(self):
        self.core.set_role_perms(USER, "resident", {"edit": True})
        self.core.post(USER, self.desk, "看一下")
        self.assertEqual(self.deliver("active")[0]["method"], "turn/steer")

    def test_desktop_is_refused_and_kept(self):
        self.core.post(USER, self.desk, "幫我看一下")
        self.assertEqual(self.deliver("idle", where=("desktop", None, "桌面版")), [])
        self.assertEqual(self.core.deliveries()[-1]["action"], "readonly_unavailable")
        self.assertIn("桌面版", self.core.deliveries()[-1]["detail"])
        self.assertEqual(len(self.core.listen("s-cx", wait=0, triggers_only=True, consume=False)["events"]), 1)   # 訊息留著


if __name__ == "__main__":
    unittest.main()
