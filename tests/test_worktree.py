"""成員的獨立程式碼副本：開（spawn --worktree）、合回（room merge）、清掉、被收時提醒。用真的 git repo 和真的核心跑。"""
import contextlib
import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from rooms import cli, dispatch, server, worktree
from rooms.core import USER, Core, RoomError
from tests.platforms import OSES, simulate


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class WorktreeBase(unittest.TestCase):
    """一間房（負責人 host、別的成員 other）、一個真的 repo、只開 Claude 成員（不碰任何帳號）。

    路徑裡有空白和中文，而且經過一層捷徑：macOS 的暫存資料夾 /var 是指到 /private/var 的捷徑，git 回的是真正的位置。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        real = Path(self._tmp.name) / "private dir"
        real.mkdir()
        tmp = Path(self._tmp.name) / "捷徑"
        tmp.symlink_to(real, target_is_directory=True)
        self.tmp = tmp
        self.repo = tmp / "my repo"
        (self.repo / "sub").mkdir(parents=True)
        self.home = tmp / "home"
        self.home.mkdir()
        env = {"HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home), "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
        git_env = mock.patch.dict(os.environ, env)
        git_env.start()
        self.addCleanup(git_env.stop)
        git(self.repo, "init", "-q")
        git(self.repo, "symbolic-ref", "HEAD", "refs/heads/trunk")       # 主線不一定叫 main
        self.write(self.repo, "a.txt", "一\n二\n三\n")
        self.write(self.repo, "b.txt", "b\n")
        self.write(self.repo, "sub/c.txt", "c\n")
        self.write(self.repo, ".gitignore", "data/\n__pycache__/\n*.local\n")
        self.commit(self.repo, "first")

        self.core = Core(str(tmp / "data"))
        for sid, name in (("s-host", "主持人"), ("s-other", "別人")):
            self.core.register(sid, "claude", name)
        self.room = self.core.create_room(USER, "甲")["room_id"]
        for sid in ("s-host", "s-other"):
            self.core.move(USER, sid, self.room)
        self.core.set_owner(USER, self.room, "s-host")
        http = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.core))
        threading.Thread(target=http.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        url = f"http://127.0.0.1:{http.server_address[1]}"
        for p in (mock.patch.object(cli, "BASE", url), mock.patch.object(dispatch, "BASE", url),
                  mock.patch.object(worktree, "ROOT", str(tmp / "copies")),
                  mock.patch.object(dispatch, "CLAUDE_MEMBERS", str(tmp / "members")),
                  mock.patch.object(dispatch, "CLAUDE_NAMES", {"c2": str(tmp / "acct")}),
                  mock.patch.object(dispatch, "in_turn", lambda session: session in self.busy),
                  mock.patch.object(cli, "spawn_notes", lambda *a: [])):
            p.start()
            self.addCleanup(p.stop)
        self.busy = set()

    def write(self, root, name, text):
        path = Path(root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def commit(self, root, message):
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", message)
        return git(root, "rev-parse", "HEAD")

    def room_cmd(self, *args, actor="s-host"):
        """照命令列跑一次 room；回印出來的 JSON，被擋下就丟 SystemExit。"""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main([args[0], *args[1:], *(["--user"] if actor == USER else ["--session", actor])])
        return json.loads(out.getvalue())

    def refused(self, *args, **kw):
        with self.assertRaises(SystemExit) as caught:
            self.room_cmd(*args, **kw)
        return str(caught.exception.code)

    def spawn(self, name="工人", *extra, cwd=None):
        return self.room_cmd("spawn", name, "開工", "--role", "改程式", "--account", "c2", "--cwd", str(cwd or self.repo), *extra)

    def split(self, name="工人", cwd=None):
        got = self.spawn(name, "--worktree", cwd=cwd)
        return got["spawned"], worktree.record(got["spawned"])

    def branches(self):
        return git(self.repo, "branch", "--format=%(refname:short)").splitlines()

    def notices(self):
        return [e for e in self.core.events[self.room] if e["type"] == "notice"]


class OpenTest(WorktreeBase):
    def test_without_the_option_the_member_shares_the_folder(self):
        got = self.spawn()
        self.assertEqual(got["cwd"], str(self.repo))
        self.assertEqual(dispatch.claude_member(got["spawned"])["cwd"], str(self.repo))
        self.assertIsNone(worktree.record(got["spawned"]))
        self.assertEqual(self.branches(), ["trunk"])

    def test_member_works_in_its_own_copy_on_every_system(self):
        for os_name in OSES:
            with self.subTest(os_name), simulate(os_name):
                session, rec = self.split(f"工人 {os_name}/1")
                cwd = Path(dispatch.claude_member(session)["cwd"])
                self.assertEqual(str(cwd), rec["path"])
                self.assertEqual(cwd.parent, self.tmp / "copies")                 # 在 repo 外面
                self.assertIn("工人", cwd.name)                                   # 名字跟成員有關
                self.assertEqual((cwd / "a.txt").read_text(encoding="utf-8"), "一\n二\n三\n")
                self.assertEqual(git(cwd, "branch", "--show-current"), rec["branch"])
                self.write(cwd, f"{os_name}.txt", "x")
                self.commit(cwd, "work")
                self.assertFalse((self.repo / f"{os_name}.txt").exists())
                self.room_cmd("merge", f"工人 {os_name}/1")
                self.assertTrue((self.repo / f"{os_name}.txt").exists())
        self.assertEqual(self.branches(), ["trunk"])

    def test_a_folder_inside_the_repo_maps_to_the_same_folder_in_the_copy(self):
        session, rec = self.split(cwd=self.repo / "sub")
        self.assertEqual(dispatch.claude_member(session)["cwd"], os.path.join(rec["path"], "sub"))
        self.assertTrue(Path(rec["cwd"], "c.txt").exists())

    def test_the_lead_is_told_what_the_copy_does_not_have(self):
        self.write(self.repo, "b.txt", "別人改到一半\n")
        got = self.spawn("工人", "--worktree")
        self.assertIn("b.txt", got["notes"][0])
        self.assertEqual(Path(got["cwd"], "b.txt").read_text(encoding="utf-8"), "b\n")

    def test_not_a_git_repo_is_a_clear_error_and_opens_nobody(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        why = self.refused("spawn", "工人", "開工", "--role", "r", "--account", "c2", "--cwd", str(plain), "--worktree")
        self.assertIn("不是 git repo", why)
        self.assertIn(str(plain), why)
        self.assertNotIn("工人", [a["name"] for a in self.core.overview()["agents"]])
        self.assertEqual(self.spawn("工人", cwd=plain)["cwd"], str(plain))          # 不加選項照舊能開

    def test_repo_without_commits_and_untracked_folder_are_refused(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        git(empty, "init", "-q")
        with self.assertRaisesRegex(RuntimeError, "還沒有任何 commit"):
            worktree.create(str(empty), "x")
        (self.repo / "new").mkdir()
        with self.assertRaisesRegex(RuntimeError, "沒有進版控"):
            worktree.create(str(self.repo / "new"), "x")

    def test_copies_never_go_inside_the_repo(self):
        with mock.patch.object(worktree, "ROOT", str(self.repo / "copies")), self.assertRaisesRegex(RuntimeError, "ROOMS_WORKTREES"):
            worktree.create(str(self.repo), "x")
        self.assertFalse((self.repo / "copies").exists())

    def test_failed_open_leaves_no_copy_behind(self):
        with mock.patch.object(dispatch, "spawn_claude", side_effect=RuntimeError("額度用完")):
            self.assertIn("額度用完", self.refused("spawn", "工人", "開工", "--role", "r", "--account", "c2", "--cwd", str(self.repo), "--worktree"))
        self.assertEqual(self.branches(), ["trunk"])
        self.assertEqual(len(git(self.repo, "worktree", "list").splitlines()), 1)

    def test_rules_say_who_commits(self):
        session, rec = self.split()
        shared = self.spawn("共用的")["spawned"]
        room = cli.call("GET", f"/api/rooms/{self.room}", session)
        for render in (dispatch.render, dispatch.render_claude):
            mine, theirs = render(room, session, []), render(room, shared, [])
            self.assertIn(rec["branch"], mine)
            self.assertIn("要自己 commit 到這條分支", mine)
            self.assertNotIn("成員只改檔、不 commit", mine)
            self.assertIn("成員只改檔、不 commit", theirs)
            self.assertNotIn(rec["branch"], theirs)


class MergeTest(WorktreeBase):
    def setUp(self):
        super().setUp()
        self.session, self.rec = self.split()
        self.copy = Path(self.rec["path"])

    def assert_untouched(self, head):
        """停下來時：主線、主工作樹、副本都是原樣，沒有留下合到一半的狀態。"""
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertTrue(self.copy.is_dir())
        self.assertEqual(git(self.copy, "status", "--porcelain"), "")
        for where in (self.repo, self.copy):
            self.assertNotEqual(subprocess.run(["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=where,
                                               capture_output=True).returncode, 0)

    def test_merge_brings_commits_back_and_cleans_up(self):
        self.write(self.copy, "new.txt", "n\n")
        head = self.commit(self.copy, "add new")
        got = self.room_cmd("merge", "工人")
        self.assertEqual((got["commits"], got["files"], got["head"], got["kept"]), (1, ["new.txt"], head, ""))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)               # 主線沒動過：直接接上
        self.assertFalse(self.copy.exists())
        self.assertEqual(self.branches(), ["trunk"])
        self.assertIn("沒有獨立副本", self.refused("merge", "工人"))

    def test_other_peoples_uncommitted_changes_are_never_swept_in(self):
        self.write(self.copy, "a.txt", "一\n二\n三\n四\n")
        self.commit(self.copy, "extend a")
        self.write(self.repo, "sub/d.txt", "d\n")
        ours = self.commit(self.repo, "main moved")
        self.write(self.repo, "b.txt", "別人 add 過\n")
        git(self.repo, "add", "b.txt")
        self.write(self.repo, "sub/c.txt", "別人改到一半\n")
        self.write(self.repo, "note.txt", "別人的新檔\n")
        before = git(self.repo, "status", "--porcelain")
        git(self.repo, "config", "merge.autoStash", "true")
        got = self.room_cmd("merge", "工人", "-m", "Merge a")
        self.assertEqual(got["files"], ["a.txt"])
        self.assertEqual(git(self.repo, "status", "--porcelain"), before)         # 那三個檔原封不動，連 add 的狀態都一樣
        self.assertEqual(git(self.repo, "diff", "--name-only", ours, "HEAD"), "a.txt")
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s"), "Merge a")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD^1"), ours)             # 主線是第一個上一代

    def test_uncommitted_change_in_the_same_file_stops_the_merge(self):
        self.write(self.copy, "a.txt", "副本的\n")
        self.commit(self.copy, "a")
        self.write(self.repo, "a.txt", "別人改到一半\n")
        head = git(self.repo, "rev-parse", "HEAD")
        why = self.refused("merge", "工人")
        self.assertIn("a.txt", why)
        self.assert_untouched(head)
        self.assertEqual((self.repo / "a.txt").read_text(encoding="utf-8"), "別人改到一半\n")

    def test_an_ignored_file_in_the_main_folder_is_not_overwritten(self):
        self.write(self.copy, "key.local", "副本的\n")
        git(self.copy, "add", "-f", "key.local")
        git(self.copy, "commit", "-q", "-m", "key")
        self.write(self.repo, "key.local", "本機的設定\n")
        head = git(self.repo, "rev-parse", "HEAD")
        self.assertIn("key.local", self.refused("merge", "工人"))
        self.assert_untouched(head)
        self.assertEqual((self.repo / "key.local").read_text(encoding="utf-8"), "本機的設定\n")

    def test_conflict_stops_and_names_the_files_then_can_be_resolved(self):
        self.write(self.copy, "a.txt", "一\n副本\n三\n")
        self.write(self.copy, "ok.txt", "ok\n")
        self.commit(self.copy, "member")
        self.write(self.repo, "a.txt", "一\n主線\n三\n")
        head = self.commit(self.repo, "main")
        why = self.refused("merge", "工人")
        self.assertIn("a.txt", why)
        self.assertNotIn("ok.txt", why)                                           # 只列衝突的
        self.assertIn("git merge trunk", why)                                      # 講得出怎麼解
        self.assert_untouched(head)
        self.assertEqual((self.repo / "a.txt").read_text(encoding="utf-8"), "一\n主線\n三\n")
        subprocess.run(["git", "merge", "trunk"], cwd=self.copy, capture_output=True)
        self.write(self.copy, "a.txt", "一\n兩邊都要\n三\n")
        self.commit(self.copy, "resolve")
        self.room_cmd("merge", "工人")
        self.assertEqual((self.repo / "a.txt").read_text(encoding="utf-8"), "一\n兩邊都要\n三\n")
        self.assertFalse(self.copy.exists())

    def test_stops_on_uncommitted_work_in_the_copy_a_running_member_or_another_branch(self):
        head = git(self.repo, "rev-parse", "HEAD")
        self.write(self.copy, "half.txt", "x")
        self.assertIn("half.txt", self.refused("merge", "工人"))
        self.commit(self.copy, "done")
        self.busy.add(self.session)
        self.assertIn("正在跑一輪", self.refused("merge", "工人"))
        self.busy.clear()
        git(self.repo, "checkout", "-q", "-b", "別的")
        self.assertIn("trunk", self.refused("merge", "工人"))
        git(self.repo, "checkout", "-q", "trunk")
        self.assert_untouched(head)

    def test_files_git_does_not_track_are_not_lost(self):
        self.write(self.copy, "x.txt", "x")
        self.commit(self.copy, "x")
        self.write(self.copy, "__pycache__/x.pyc", "")
        self.write(self.copy, "data/result.json", "{}")
        got = self.room_cmd("merge", "工人")
        self.assertIn("data/", got["kept"])
        self.assertNotIn("__pycache__", got["kept"])                               # 重跑就有的快取不用問
        self.assertTrue((self.repo / "x.txt").exists())
        self.assertTrue((self.copy / "data/result.json").exists())
        self.assertEqual([r["member"] for r in self.room_cmd("merge")], ["工人"])     # 不寫名字：列出還在的
        self.room_cmd("merge", "工人", "--discard")
        self.assertFalse(self.copy.exists())
        self.assertEqual((self.branches(), self.room_cmd("merge")), (["trunk"], []))

    def test_discard_throws_the_copy_away_without_merging(self):
        self.write(self.copy, "x.txt", "x")
        tip = self.commit(self.copy, "x")
        head = git(self.repo, "rev-parse", "HEAD")
        got = self.room_cmd("merge", "工人", "--discard")
        self.assertEqual((got["discarded_commits"], got["head"]), (1, tip))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertFalse(self.copy.exists())

    def test_only_the_lead_the_user_or_a_global_role_that_may_edit(self):
        self.write(self.copy, "x.txt", "x")
        self.commit(self.copy, "x")
        for actor in ("s-other", self.session):
            self.assertIn("負責人", self.refused("merge", "工人", actor=actor))
        self.core.register("s-res", "claude", "常駐一")
        self.core.set_global(USER, "s-res", "resident")
        self.refused("merge", "工人", actor="s-res")                                # 職位預設不准改檔
        self.assertFalse((self.repo / "x.txt").exists())
        self.room_cmd("merge", "工人", actor=USER)
        self.assertTrue((self.repo / "x.txt").exists())

    def test_called_back_after_the_merge_gets_a_fresh_copy_at_the_same_place(self):
        self.write(self.copy, "x.txt", "x")
        self.commit(self.copy, "x")
        self.room_cmd("merge", "工人")
        self.write(self.repo, "later.txt", "later")
        head = self.commit(self.repo, "later")
        worker = dispatch.HeadlessClaudeWorker(self.session)
        self.assertTrue(worker.copy_ready([{"seq": 1}]))
        self.assertEqual(git(self.copy, "rev-parse", "HEAD"), head)                # 從主線現在的樣子開始
        self.assertEqual(git(self.copy, "branch", "--show-current"), self.rec["branch"])
        self.write(self.copy, "y.txt", "y")
        self.commit(self.copy, "y")
        self.room_cmd("merge", "工人")
        self.assertTrue((self.repo / "y.txt").exists())

    def test_a_copy_folder_someone_deleted_comes_back_with_its_commits(self):
        self.write(self.copy, "x.txt", "x")
        self.commit(self.copy, "x")
        subprocess.run(["rm", "-rf", str(self.copy)], check=True)
        self.assertIn("commit 沒有掉", self.refused("merge", "工人"))
        worktree.ready(self.session)
        self.assertTrue((self.copy / "x.txt").exists())


class TakenOffTest(WorktreeBase):
    def setUp(self):
        super().setUp()
        self.session, self.rec = self.split()
        self.copy = Path(self.rec["path"])

    def work(self):
        self.write(self.copy, "x.txt", "x")
        self.commit(self.copy, "x")
        self.write(self.copy, "half.txt", "h")

    def test_off_tells_the_lead_and_deletes_nothing(self):
        self.work()
        got = self.room_cmd("off", "工人")
        self.assertIn("還有沒合的東西", got["copy"])
        self.assertIn("1 個 commit", got["copy"])
        self.assertTrue((self.copy / "half.txt").exists())
        dispatch.worktree_scan()
        self.assertEqual(self.notices(), [])                                       # 收的人就是負責人，指令裡講過了

    def test_the_dispatcher_wakes_the_lead_once_however_it_was_taken(self):
        self.work()
        dispatch.worktree_scan()
        self.assertEqual(self.notices(), [])                                       # 還在做事：不提醒
        for take in (lambda: self.core.set_off(self.session, self.session, True),    # 它自己下線
                     lambda: self.core.move(USER, self.session, None)):              # 使用者在畫面上移出房間
            with self.subTest():
                before = len(self.notices())
                take()
                self.busy.add(self.session)
                dispatch.worktree_scan()
                self.assertEqual(len(self.notices()), before)                      # 那一輪還沒跑完，等它
                self.busy.clear()
                dispatch.worktree_scan()
                dispatch.worktree_scan()
                rows = self.notices()[before:]
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["wake"], ["s-host"])
                self.assertIn("half.txt", rows[0]["text"])
                self.assertIn(self.rec["path"], rows[0]["text"])
                self.core.set_off(USER, self.session, False)
                dispatch.worktree_scan()
        self.assertTrue((self.copy / "half.txt").exists())

    def test_nothing_to_merge_is_not_a_reminder(self):
        got = self.room_cmd("off", "工人")
        self.assertIn("沒有要合的東西", got["copy"])
        self.core.set_off(USER, self.session, False)
        self.core.set_off(USER, self.session, True)
        dispatch.worktree_scan()
        self.assertEqual(self.notices(), [])

    def test_members_without_a_copy_are_taken_off_as_before(self):
        self.spawn("共用的")
        self.assertNotIn("copy", self.room_cmd("off", "共用的"))

    def test_members_cannot_send_the_reminder_themselves(self):
        with self.assertRaises(RoomError):
            self.core.worktree_alert("s-other", self.session, self.room, 1)


if __name__ == "__main__":
    unittest.main()
