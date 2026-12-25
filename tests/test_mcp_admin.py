"""MCP 的管理工具（開成員等）與身分綁定：身分只認 Codex 在 _meta 帶的 threadId，管理動作沿用 room 指令的流程與檢查。"""
import importlib.util
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from rooms import cli, dispatch, titles

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("rooms_mcp_server", REPO / "adapters" / "mcp" / "server.py")
mcp = importlib.util.module_from_spec(_spec)
_env = dict(os.environ)
_spec.loader.exec_module(mcp)
# server.py 啟動時把 local.env 補進環境變數（Codex 直接啟動它時要用）；測試行程不能留著，後面的測試會讀到這台機器的設定
os.environ.clear()
os.environ.update(_env)

RES = "019a-resident-thread"
LIMITED = {"edit": False, "spawn": True, "cross_room": True}


def meta(thread=RES):
    return {"threadId": thread, "x-codex-turn-metadata": {"thread_id": thread, "sandbox_mode": "read-only"}}


class FakeCore:
    """cli.call 的替身：一個常駐（RES，專屬管道 R9）、一間別人負責的房 R1，記下每個呼叫。"""

    def __init__(self, perms=None):
        self.perms = dict(LIMITED if perms is None else perms)
        self.calls = []

    def __call__(self, method, path, actor=None, **params):
        self.calls.append((method, path, actor, params))
        if path == "/api/perms":
            return {"kind": "resident", "title": "常駐", "perms": self.perms} if params.get("session") == RES \
                else {"kind": "", "perms": None}
        if path == "/api/rooms/R1":
            return {"room_id": "R1", "owner": "host", "desk": None, "name": "專案甲"}
        if path == "/api/rooms/R9":
            return {"room_id": "R9", "owner": RES, "desk": RES, "name": "常駐"}
        if path == "/api/rooms/R1/tools":
            return [{"id": "K1", "repo": str(REPO)}]
        if path == "/api/overview":
            return {"globals": {RES: {"kind": "resident"}}, "agents": []}
        if path.endswith("/post"):
            return {"seq": 1}
        return {}


class McpAdminTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.core = FakeCore()
        self.spawned = []

        def fake_spawn(cwd, account=None, model=None, effort=None):
            self.spawned.append((cwd, account, model))
            return "new-thread", "/home/x/.codex"
        self.patches = [
            mock.patch.object(cli, "call", side_effect=self.core),
            mock.patch.object(dispatch, "spawn", side_effect=fake_spawn),
            mock.patch.object(dispatch, "refresh_accounts"),
            mock.patch.object(dispatch, "NAMES", {"/home/x/.codex": "codex", "/home/x/.codex-work": "work"}),
            mock.patch.object(dispatch, "ACCOUNTS", ["/home/x/.codex", "/home/x/.codex-work"]),
            mock.patch.object(dispatch, "CLAUDE_NAMES", {"claude": "/home/x/.claude"}),
            mock.patch.object(dispatch, "resume_hint", return_value="codex resume new-thread"),
            mock.patch.object(cli, "spawn_notes", return_value=[]),
            mock.patch.object(titles, "codex", return_value={RES: ("常駐", self.tmp.name)}),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def call(self, name, arguments, given_meta=None):
        """照 MCP 伺服器收到 tools/call 的樣子跑一次；stdout 一定要乾淨（那是 MCP 的通道）。"""
        server = mcp.Server()
        server.initialized = True
        out = io.StringIO()
        with redirect_stdout(out):
            result = server.dispatch("tools/call", {"name": name, "arguments": arguments,
                                                    **({"_meta": given_meta} if given_meta is not None else {})})
        self.assertEqual(out.getvalue(), "")
        text = result["content"][0]["text"]
        return (text, True) if result["isError"] else (json.loads(text), False)

    def spawn_args(self, **extra):
        return dict({"room_id": "R9", "name": "研究員", "role": "查資料", "text": "去查 X"}, **extra)

    def registered(self):
        return [p for m, p, a, p2 in self.core.calls if p == "/api/register"]

    def test_spawn_runs_as_the_codex_thread(self):
        got, error = self.call("room_spawn", self.spawn_args(account="work", model="gpt-x"), meta())
        self.assertFalse(error, got)
        self.assertEqual(got["spawned"], "new-thread")
        self.assertEqual(self.spawned, [(self.tmp.name, "work", "gpt-x")])     # 開在常駐自己對話的資料夾
        register = next(c for c in self.core.calls if c[1] == "/api/register")
        self.assertEqual(register[3]["spawned_by"], RES)                         # 核心登記時看到的是 Codex 帶來的身分
        post = next(c for c in self.core.calls if c[1].endswith("/post"))
        self.assertEqual((post[1], post[2]), ("/api/rooms/R9/post", RES))
        self.assertTrue(post[3]["text"].startswith("@研究員 "))

    def test_spawn_brief_marks_the_spawner_in_turn(self):
        # 交代裡寫「做完 @我」：派工的人正在跑這一輪，核心才不會把這則當成叫醒自己
        with mock.patch.object(dispatch, "in_turn", return_value=True):
            got, error = self.call("room_spawn", self.spawn_args(text="做完 @常駐 回報"), meta())
        self.assertFalse(error, got)
        post = next(c for c in self.core.calls if c[1].endswith("/post"))
        self.assertEqual(post[3].get("in_turn"), "1")

    def test_spawn_in_a_linked_tool_repo(self):
        got, error = self.call("room_spawn", self.spawn_args(room_id="R1", tool_id="K1"), meta())
        self.assertFalse(error, got)
        self.assertEqual(self.spawned[0][0], str(REPO))
        text, error = self.call("room_spawn", self.spawn_args(room_id="R1", tool_id="K7"), meta())
        self.assertTrue(error)
        self.assertIn("沒有接上 K7", text)

    def test_spawn_refused_by_role_perms_before_opening_anything(self):
        self.core.perms["spawn"] = False
        text, error = self.call("room_spawn", self.spawn_args(), meta())
        self.assertTrue(error)
        self.assertIn("開新成員", text)
        self.assertIn("只有使用者能改", text)
        self.assertEqual(self.spawned, [])
        self.assertEqual(self.registered(), [])

    def test_worktree_option_and_merge_use_the_same_steps_as_the_command(self):
        text, error = self.call("room_spawn", self.spawn_args(worktree=True), meta())
        self.assertTrue(error)
        self.assertIn("不是 git repo", text)                                      # 沒有 git 的資料夾：講清楚，不開成員
        self.assertEqual((self.spawned, self.registered()), ([], []))
        with mock.patch.object(cli, "merge_copy", return_value={"commits": 1}) as merge:
            got, error = self.call("room_merge", {"target": "m1", "discard": True}, meta())
        self.assertFalse(error, got)
        self.assertEqual(merge.call_args.args, (RES, None, "m1", True, None))
        text, error = self.call("room_merge", {"target": "m1"})                   # 沒有可信身分不執行
        self.assertTrue(error)

    def test_cross_room_off_refuses_other_rooms_before_spawning(self):
        self.core.perms["cross_room"] = False
        text, error = self.call("room_spawn", self.spawn_args(room_id="R1"), meta())
        self.assertTrue(error)
        self.assertIn("專屬管道以外", text)
        self.assertEqual(self.spawned, [])
        _, error = self.call("room_spawn", self.spawn_args(room_id="R9"), meta())   # 自己的專屬管道照常
        self.assertFalse(error)

    def test_no_trusted_identity_no_admin(self):
        for given in (None, {}, {"progressToken": 1}):
            text, error = self.call("room_spawn", dict(self.spawn_args(), session=RES), given)
            self.assertTrue(error)
            self.assertIn("可信的呼叫者身分", text)
        self.assertEqual(self.core.calls, [])
        self.assertEqual(self.spawned, [])

    def test_cannot_impersonate(self):
        text, error = self.call("room_spawn", dict(self.spawn_args(), session=RES), meta("someone-else"))
        self.assertTrue(error)
        self.assertIn("不能用別的 session", text)
        text, error = self.call("room_spawn", self.spawn_args(),
                                {"threadId": "someone-else", "x-codex-turn-metadata": {"thread_id": RES}})
        self.assertTrue(error)
        self.assertIn("不一致", text)
        self.assertEqual(self.spawned, [])
        _, error = self.call("room_spawn", dict(self.spawn_args(), session=RES), meta())   # 寫自己的沒關係
        self.assertFalse(error)

    def test_only_registered_accounts(self):
        text, error = self.call("room_spawn", self.spawn_args(account="/tmp/evil-home"), meta())
        self.assertTrue(error)
        self.assertIn("沒有這個帳號", text)
        self.assertIn("work", text)
        self.assertEqual(self.spawned, [])

    def test_model_cannot_pass_paths_modes_or_shell(self):
        for extra in ({"cwd": "/"}, {"mode": "bypassPermissions"}, {"sandbox": "danger-full-access"},
                      {"home": "/tmp"}, {"effort": "high"}, {"command": "rm -rf /"}):
            text, error = self.call("room_spawn", self.spawn_args(**extra), meta())
            self.assertTrue(error)
            self.assertTrue(text.startswith("未知參數"), text)
        self.assertEqual(self.spawned, [])

    def test_member_without_rights_is_refused_by_the_same_check_as_the_cli(self):
        text, error = self.call("room_spawn", self.spawn_args(room_id="R1"), meta("plain-member"))
        self.assertTrue(error)
        self.assertIn("只有使用者、全域角色或房間負責人能開新成員", text)
        self.assertEqual(self.spawned, [])

    def test_cwd_unknown_is_refused(self):
        with mock.patch.object(titles, "codex", return_value={}):
            text, error = self.call("room_spawn", self.spawn_args(), meta())
        self.assertTrue(error)
        self.assertIn("tool_id", text)
        self.assertEqual(self.spawned, [])

    def test_ordinary_tools_keep_working_for_old_clients(self):
        with mock.patch.object(mcp, "http", return_value=[{"room_id": "R1", "members": [{"session": "member-a"}]}]) as http:
            got, error = self.call("room_who", {"session": "member-a"})
        self.assertFalse(error)
        self.assertEqual(http.call_args_list[0].kwargs, {"as": "member-a"})

    def test_quota_lists_accounts(self):
        with mock.patch.object(cli, "accounts_now", return_value=[{"name": "codex", "kind": "codex", "usage": {}}]), \
                mock.patch("rooms.quota.line", return_value="codex 5 小時 10%"):
            got, error = self.call("room_quota", {}, meta())
        self.assertFalse(error, got)
        self.assertEqual(got, ["codex 5 小時 10%"])

    def test_other_admin_tools_act_as_the_codex_thread(self):
        for name, args, path in (("room_role", {"target": "m1", "text": "整理"}, "/api/role"),
                                 ("room_off", {"target": "m1"}, "/api/off"),
                                 ("room_on", {"target": "m1"}, "/api/off"),
                                 ("room_hops", {"room_id": "R1", "limit": 0}, "/api/rooms/R1/hops"),
                                 ("room_resume", {"room_id": "R1"}, "/api/rooms/R1/resume"),
                                 ("room_dm_read", {"target": "m1"}, "/api/dm/read"),
                                 ("room_wake_at", {"at": "14:00", "note": "看結果"}, "/api/wake_at"),
                                 ("room_wake_at_list", {}, "/api/wake_at"),
                                 ("room_wake_at_cancel", {"id": "W1"}, "/api/wake_at/cancel"),
                                 ("room_host_assign", {"room_id": "R1", "target": "m1"}, "/api/rooms/R1/owner")):
            self.core.calls.clear()
            _, error = self.call(name, args, meta())
            self.assertFalse(error, name)
            sent = [c for c in self.core.calls if c[1] == path]
            self.assertEqual(sent[-1][2], RES, name)


if __name__ == "__main__":
    unittest.main()
