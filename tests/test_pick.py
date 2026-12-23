import json
import os
import tempfile
import time
import unittest
from unittest import mock

from rooms import claude_records as cr, dispatch, pick
from tests.platforms import simulate

A1, O1 = "11111111-1111-4111-8111-111111111111", "aaaaaaaa-1111-4111-8111-111111111111"
A2, O2 = "22222222-2222-4222-8222-222222222222", "bbbbbbbb-2222-4222-8222-222222222222"
C = lambda r: json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n"


def user(text, **kw):
    return C(dict({"type": "user", "message": {"role": "user", "content": text}}, **kw))


def owner(acc, org):
    return C({"type": "session-owner", "accountUuid": acc, "organizationUuid": org, "sessionId": "x"})


RC_ON = C({"type": "system", "subtype": "bridge_status", "content": "/remote-control is active · x"})


class Base(unittest.TestCase):
    """假的兩個帳號：主帳號 ~/.claude（設定在家目錄的 .claude.json）、第二個帳號；projects 資料夾共用。"""
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.main = os.path.join(self.tmp, ".claude")
        self.second = os.path.join(self.tmp, ".claude-two")
        for folder, (acc, org) in ((self.tmp, (A1, O1)), (self.second, (A2, O2))):
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, ".claude.json"), "w") as fh:
                json.dump({"oauthAccount": {"accountUuid": acc, "organizationUuid": org}}, fh)
        self.cwd = os.getcwd()
        self.project = os.path.join(self.main, "projects", pick.project_name(self.cwd))
        self.other = os.path.join(self.main, "projects", "-somewhere-else")
        os.makedirs(self.project)
        os.makedirs(self.other)
        os.symlink(os.path.join(self.main, "projects"), os.path.join(self.second, "projects"))
        self.state = os.path.join(self.tmp, "state")
        for p in (mock.patch.object(dispatch, "CLAUDE_HOME", self.main),
                  mock.patch.dict(dispatch.CLAUDE_NAMES, {"claude-two": self.second}, clear=True),
                  mock.patch.object(cr, "STATE_DIR", self.state),
                  mock.patch.object(dispatch, "CLAUDE_MEMBERS", os.path.join(self.state, "members")),
                  mock.patch("rooms.quota.accounts", return_value=[
                      {"name": "claude", "kind": "claude", "home": self.main},
                      {"name": "claude2", "kind": "claude", "home": self.second}]),
                  mock.patch.dict(os.environ, {}, clear=False)):
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop("ROOMS_ACCOUNT_SWITCH", None)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)

    def convo(self, folder, sid, *lines, age=0):
        path = os.path.join(folder, sid + ".jsonl")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("".join(lines))
        t = time.time() - age
        os.utime(path, (t, t))
        return path


class ListTest(Base):
    def test_lists_this_folder_once_newest_first_and_all_with_flag(self):
        self.convo(self.project, "old", user("舊的", cwd=self.cwd), age=7200)
        self.convo(self.project, "new", user("新的", cwd=self.cwd), age=60)
        self.convo(self.other, "far", user("別的資料夾"), age=10)
        homes = dispatch.claude_homes()
        self.assertEqual(len(homes), 2)
        rows = pick.conversations(homes, self.cwd)
        self.assertEqual([r["session"] for r in rows], ["new", "old"])            # 兩個帳號共用資料夾：不重複
        self.assertEqual([r["session"] for r in pick.conversations(homes, self.cwd, every=True)], ["far", "new", "old"])

    def test_project_folder_name_matches_claude_code(self):
        self.assertEqual(pick.project_name("/home/u/my repo.v2"), "-home-u-my-repo-v2")

    def test_label_shows_name_age_and_size(self):
        row = {"name": "整理標註", "mtime": time.time() - 7200, "size": 3 * 1024 * 1024, "session": "s"}
        self.assertEqual(pick.label(row), "整理標註  ·  2 小時前  ·  3.0MB")


class NameTest(Base):
    def name(self, *lines):
        path = self.convo(self.project, "n", *lines)
        return pick.read_summary(path, os.path.getsize(path))["name"]

    def test_last_custom_title_then_last_ai_title_then_first_user_words(self):
        first = user("<command-name>/clear</command-name>") + user("系統提醒", isMeta=True) + user("幫我整理   標註\n檔")
        self.assertEqual(self.name(first), "幫我整理 標註 檔")
        ai = C({"type": "ai-title", "aiTitle": "舊標題"}) + C({"type": "ai-title", "aiTitle": "新標題"})
        self.assertEqual(self.name(first, ai), "新標題")
        custom = C({"type": "custom-title", "customTitle": "我取的"}) + C({"type": "custom-title", "customTitle": "改過的"})
        self.assertEqual(self.name(first, custom, ai), "改過的")

    def test_only_reads_the_start_and_end(self):
        pad = user("x" * 100) * 40                                                  # 約 5KB，開頭結尾各讀 1KB 就碰不到中間
        with mock.patch.object(pick, "EDGE", 1024):
            self.assertEqual(self.name(user("第一句"), pad, C({"type": "custom-title", "customTitle": "中間的"}), pad), "第一句")
            self.assertEqual(self.name(user("第一句"), pad, C({"type": "custom-title", "customTitle": "結尾的"})), "結尾的")

    def test_cache_reads_only_changed_files(self):
        path = self.convo(self.project, "c", user("第一句", cwd=self.cwd))
        rows = pick.summaries(pick.conversations(dispatch.claude_homes(), self.cwd))
        self.assertEqual((rows[0]["name"], rows[0]["cwd"]), ("第一句", self.cwd))
        self.assertTrue(os.path.exists(os.path.join(self.state, pick.CACHE_FILE)))
        with mock.patch.object(pick, "read_summary", side_effect=AssertionError("沒變還讀")):
            self.assertEqual(pick.summaries(pick.conversations(dispatch.claude_homes(), self.cwd))[0]["name"], "第一句")
        with open(path, "a") as fh:
            fh.write(C({"type": "custom-title", "customTitle": "改名了"}))
        self.assertEqual(pick.summaries(pick.conversations(dispatch.claude_homes(), self.cwd))[0]["name"], "改名了")


class PickerTest(unittest.TestCase):
    def test_arrows_typing_enter_and_escape(self):
        rows = [{"name": "整理標註", "session": "a1"}, {"name": "修房間", "session": "b2"}, {"name": "標註第二批", "session": "c3"}]
        p = pick.Picker(rows)
        p.key("DOWN"); p.key("DOWN"); p.key("DOWN")
        self.assertEqual(p.current["session"], "c3")
        p.key("UP")
        self.assertEqual(p.current["session"], "b2")
        for ch in "標註":
            p.key(ch)
        self.assertEqual([r["session"] for r in p.shown], ["a1", "c3"])
        self.assertEqual(p.current["session"], "a1")
        p.key("BACKSPACE"); p.key("BACKSPACE"); p.key("b"); p.key("2")
        self.assertEqual(p.key("ENTER"), "open")
        self.assertEqual(p.current["session"], "b2")
        p.key("z")
        self.assertIsNone(p.key("ENTER"))                                           # 沒有符合的：Enter 不開
        self.assertEqual(p.key("ESC"), "quit")

    def test_clip_counts_wide_characters(self):
        self.assertEqual(pick.clip("中文abc", 5), "中文a")


class ResumeTest(Base):
    def setUp(self):
        super().setUp()
        self.picked = self.convo(self.project, "pk", user("要開的", cwd=self.cwd), owner(A2, O2), RC_ON, age=100)
        self.other_file = self.convo(self.project, "ot", user("不要動", cwd=self.cwd), owner(A2, O2), age=200)
        self.untouched = open(self.other_file, "rb").read()
        self.ran = []
        self.pty = "off"

    def run_pick(self, account="", choice="pk", alive=False):
        chooser = lambda rows, heading: next(r for r in rows if r["session"] == choice)
        with mock.patch.object(dispatch, "claude_alive", return_value=alive), \
                mock.patch.object(dispatch, "CLAUDE_BIN", "claude"), \
                mock.patch.dict(os.environ, {"ROOMS_PTY_SHELL": self.pty}):
            return pick.main(account, cwd=self.cwd, chooser=chooser,
                             execute=lambda exe, args, env: self.ran.append((args, env)), out=lambda *a: None)

    def test_same_account_keeps_rc_and_execs_in_this_terminal(self):
        self.assertEqual(self.run_pick("claude2"), 0)
        args, env = self.ran[0]
        self.assertEqual(args, ["claude", "--resume", "pk", "--remote-control"])
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], self.second)
        self.assertEqual(open(self.other_file, "rb").read(), self.untouched)

    def test_switching_account_rewrites_only_the_picked_one_and_drops_rc(self):
        before = os.stat(self.picked)
        self.assertEqual(self.run_pick(), 0)
        args, env = self.ran[0]
        self.assertEqual(args, ["claude", "--resume", "pk"])
        self.assertNotIn("CLAUDE_CONFIG_DIR", env)
        self.assertIn(A1, open(self.picked).read())
        self.assertNotIn(A2, open(self.picked).read())
        self.assertEqual(os.stat(self.picked).st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(open(self.other_file, "rb").read(), self.untouched)       # 其他對話一個位元組都不動

    def test_open_conversation_is_not_opened_or_touched(self):
        before = open(self.picked, "rb").read()
        self.assertEqual(self.run_pick(alive=True), 1)
        self.assertEqual(self.ran, [])
        self.assertEqual(open(self.picked, "rb").read(), before)

    def test_unknown_account_is_refused(self):
        with self.assertRaises(SystemExit):
            self.run_pick("nobody")

    def test_same_flow_on_every_system(self):
        # 沒有系統判斷的程式：macOS（沒有 posix_fadvise）、WSL、Linux 都走同一條路
        for system in ("darwin", "wsl", "linux"):
            self.ran.clear()
            self.convo(self.project, "pk", user("要開的", cwd=self.cwd), owner(A2, O2), RC_ON, age=100)
            fadvise = mock.patch.object(os, "posix_fadvise", None, create=True) if system == "darwin" else mock.patch.dict({})
            with simulate(system), fadvise:
                self.assertEqual(self.run_pick("claude2"), 0)
            self.assertEqual(self.ran[0][0][-1], "--remote-control", system)


class PickWrapTest(ResumeTest):
    """room pick 換成 claude 時包輸入外殼，房間的「立刻送」才打得進去；ROOMS_PTY_SHELL=off 就照原本的開。"""

    def test_pick_runs_claude_inside_the_input_shell(self):
        self.pty = ""
        self.assertEqual(self.run_pick("claude2"), 0)
        args, _ = self.ran[0]
        self.assertTrue(args[2].endswith(os.path.join("rooms", "ptyshell.py")), args)
        self.assertEqual(args[3:], ["--", "claude", "--resume", "pk", "--remote-control"])

    def test_off_switch_and_missing_shell_open_plain(self):
        self.assertEqual(self.run_pick("claude2"), 0)
        self.assertEqual(self.ran[0][0][0], "claude")
        self.ran.clear()
        self.pty = ""
        with mock.patch.object(dispatch, "ROOT", "/搬走了"):
            self.assertEqual(self.run_pick("claude2"), 0)
        self.assertEqual(self.ran[0][0][0], "claude")


class OpenClaudeRuleTest(Base):
    """房間開視窗（open_claude）也照同一條 RC 規則：同帳號照最後狀態，換帳號不帶。"""
    def script(self, home):
        state = tempfile.mkdtemp()
        with mock.patch.dict(os.environ, {"HOME": state}), mock.patch.object(dispatch, "CLAUDE_OPEN", "true"), \
                mock.patch("subprocess.Popen"):
            dispatch.open_claude("w1", "x", self.cwd, None, home, prompt=None)
        return open(os.path.join(state, ".local/state/agent-rooms/reopen-w1.sh")).read()

    def test_same_account_and_switched_account(self):
        self.convo(self.project, "w1", user("hi", cwd=self.cwd), owner(A2, O2), RC_ON, age=100)
        self.assertIn("--remote-control", self.script(self.second))
        self.assertNotIn("--remote-control", self.script(self.main))           # 換到主帳號：不帶，帳號紀錄改成主帳號
        self.assertNotIn(A2, open(os.path.join(self.project, "w1.jsonl")).read())


class BackgroundTurnRuleTest(Base):
    """背景成員接著跑一輪（claude -p --resume）之前，也跟開視窗一樣把紀錄的帳號改成這一輪要用的帳號：
    使用者用帳號選單在別的帳號開過它的視窗後，背景照原帳號續輪不能變成跨帳號續接（2.1.341 起會停下來問）。"""
    def run_turn(self, home_name):
        seen = os.path.join(self.tmp, "seen.txt")
        fake = os.path.join(self.tmp, "fake-claude")
        with open(fake, "w") as fh:
            fh.write("#!/usr/bin/env python3\nimport glob, json, os, sys\nsys.stdin.readline()\n"
                     f"p = glob.glob(os.path.join({self.main!r}, 'projects', '*', 'bg1.jsonl'))[0]\n"
                     f"open({seen!r}, 'w').write(open(p).read())\n"
                     "print(json.dumps({'is_error': False, 'result': '', 'duration_ms': 1}))\n")
        os.chmod(fake, 0o755)
        os.makedirs(dispatch.CLAUDE_MEMBERS, exist_ok=True)
        with open(os.path.join(dispatch.CLAUDE_MEMBERS, "bg1.json"), "w") as fh:
            json.dump({"account": home_name, "home": self.second if home_name == "claude-two" else self.main,
                       "cwd": self.cwd, "model": None, "effort": None, "mode": "auto", "started": True}, fh)
        with mock.patch.object(dispatch, "CLAUDE_BIN", fake), mock.patch.object(dispatch, "call", lambda *a, **k: {}), \
                mock.patch.object(dispatch, "render_claude", lambda *a: "訊息"), \
                mock.patch("rooms.quota.claude_token", return_value=None):
            dispatch.HeadlessClaudeWorker("bg1").turn("R1", [{"seq": 1}])
        return open(seen).read()

    def test_resume_on_the_member_account_after_a_window_on_another_account(self):
        # 成員設定在第二帳號；使用者在主帳號開過它的視窗，紀錄最後的 owner 是主帳號
        path = self.convo(self.project, "bg1", user("hi", cwd=self.cwd), owner(A2, O2), owner(A1, O1), RC_ON, age=100)
        before = os.stat(path)
        seen = self.run_turn("claude-two")
        self.assertNotIn(A1, seen)                    # claude 起來時讀到的紀錄已經全是第二帳號
        self.assertIn(A2, seen)
        self.assertEqual(os.path.getsize(path), before.st_size - len(RC_ON.encode()))   # 換帳號照規則拿掉 RC 紀錄（可還原）

    def test_same_account_resume_leaves_the_record_alone(self):
        path = self.convo(self.project, "bg1", user("hi", cwd=self.cwd), owner(A2, O2), RC_ON, age=100)
        before = open(path, "rb").read()
        self.run_turn("claude-two")
        self.assertEqual(open(path, "rb").read(), before)


class WindowAccountsTest(Base):
    def test_names_follow_the_quota_column_and_one_account_means_no_menu(self):
        self.assertEqual([r["name"] for r in dispatch.window_accounts("claude")], ["claude", "claude2"])
        self.assertEqual(dispatch.account_home("claude", "claude2"), self.second)
        self.assertIsNone(dispatch.account_home("claude", "/etc"))                   # 只認名字，不收路徑
        # 第二個資料夾登入的其實是同一個帳號：只剩一個，不出選單
        with open(os.path.join(self.second, ".claude.json"), "w") as fh:
            json.dump({"oauthAccount": {"accountUuid": A1, "organizationUuid": O1}}, fh)
        self.assertEqual(dispatch.window_accounts("claude"), [])

    def test_codex_is_counted_separately(self):
        with mock.patch.object(dispatch, "ACCOUNTS", ["/h/.codex"]), mock.patch.dict(dispatch.NAMES, {"/h/.codex": "codex"}, clear=True):
            self.assertEqual(dispatch.window_accounts("codex"), [])
        with mock.patch.object(dispatch, "ACCOUNTS", ["/h/.codex", "/h/.codex-b"]), \
                mock.patch.dict(dispatch.NAMES, {"/h/.codex": "codex", "/h/.codex-b": "codex-b"}, clear=True):
            self.assertEqual([r["name"] for r in dispatch.window_accounts("codex")], ["codex", "codex-b"])


if __name__ == "__main__":
    unittest.main()
