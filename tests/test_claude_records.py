import glob
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from rooms import claude_records as cr

OWNER = '{"type":"session-owner","accountUuid":"aaaa","sessionId":"s1"}\n'
BRIDGE = '{"type":"bridge-session","sessionId":"s1","bridgeSessionId":"cse_1","ownerAccountUuid":"aaaa"}\n'
TALK = '{"parentUuid":null,"type":"user","message":{"role":"user","content":"hi"},"userType":"external","version":"2.1.300"}\n'


class StripTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state = os.path.join(self.tmp, "state")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(os.path.join(self.home, "projects", "p"))
        self.path = os.path.join(self.home, "projects", "p", "s1.jsonl")
        with open(self.path, "w") as fh:
            fh.write(TALK + OWNER + TALK + BRIDGE + TALK)
        old = time.time() - 3600
        os.utime(self.path, (old, old))
        self.p = mock.patch.object(cr, "STATE_DIR", self.state)
        self.p.start()
        self.env = mock.patch.dict(os.environ, {"ROOMS_CLEAR_SESSION_OWNER": "1"})   # 刪除預設關，這組測試明確打開
        self.env.start()

    def tearDown(self):
        self.p.stop()
        self.env.stop()

    def test_idle_closed_conversation_loses_only_owner_lines_and_keeps_its_time(self):
        before = os.stat(self.path).st_mtime_ns
        self.assertEqual(cr.strip_file(self.path, lambda s: False), 2)
        text = open(self.path).read()
        self.assertNotIn("session-owner", text)
        self.assertNotIn("bridge-session", text)
        self.assertEqual(text.count('"type":"user"'), 3)                 # 對話內容一行都沒少
        self.assertEqual(os.stat(self.path).st_mtime_ns, before)          # /resume 清單順序不變

    def test_open_or_recently_written_conversations_are_left_alone(self):
        self.assertIsNone(cr.strip_file(self.path, lambda s: s == "s1"))  # 有程式開著
        os.utime(self.path, None)
        self.assertIsNone(cr.strip_file(self.path, lambda s: False))      # 剛寫過
        self.assertIn("session-owner", open(self.path).read())

    def test_removed_lines_can_be_put_back(self):
        original = open(self.path).read()
        cr.strip_file(self.path, lambda s: False)
        kept = [os.path.join(self.state, "owner-strip", f) for f in os.listdir(os.path.join(self.state, "owner-strip"))]
        cr.restore(kept[0])
        self.assertEqual(open(self.path).read(), original)

    def test_sweep_skips_unchanged_files_and_can_be_turned_off(self):
        self.assertEqual(list(cr.strip_all([self.home], lambda s: False, log=lambda *a: None).values()), [2])
        self.assertEqual(cr.strip_all([self.home], lambda s: False, log=lambda *a: None), {})
        with open(self.path, "a") as fh:
            fh.write(OWNER)
        old = time.time() - 3600
        os.utime(self.path, (old, old))
        with mock.patch.dict(os.environ, {"ROOMS_CLEAR_SESSION_OWNER": "0"}):
            self.assertEqual(cr.strip_all([self.home], lambda s: False, log=lambda *a: None), {})
        self.assertIn("session-owner", open(self.path).read())

    def test_two_accounts_sharing_a_folder_count_once(self):
        os.symlink(self.home, os.path.join(self.tmp, "home2"))
        self.assertEqual(len(cr.files([self.home, os.path.join(self.tmp, "home2")])), 1)


class WatchTest(StripTest):
    def test_first_scan_is_the_baseline_then_each_change_is_reported_once(self):
        self.assertEqual(cr.watch([self.home]), [])                       # 基準：舊的都不報
        removed = {"type": "attachment", "timestamp": "2026-11-05T05:17:33Z", "version": "2.1.318", "userType": "external",
                   "attachment": {"type": "deferred_tools_delta", "removedNames": ["WebFetch", "mcp__x__y"]}}
        plugin = {"type": "attachment", "plugin": {"version": "9.9.9"}}
        agent = {"type": "attachment", "attachment": {"type": "agent_listing_delta", "builtInTypes": ["web-fetch"]}}
        with open(self.path, "a") as fh:
            fh.write(json.dumps(removed) + "\n" + json.dumps(agent) + "\n" + json.dumps(plugin) + "\n" + '{"type":"brand-new-record"}\n')
        got = {(k, w) for k, w, *_ in cr.watch([self.home])}
        self.assertEqual(got, {("removed_tool", "WebFetch"), ("builtin_agent", "web-fetch"),
                               ("record", "brand-new-record"), ("record", "attachment"), ("version", "2.1.318")})
        with open(self.path, "a") as fh:
            fh.write(json.dumps(removed) + "\n")
        self.assertEqual(cr.watch([self.home]), [])                       # 同一件不重報
        text = cr.describe([("removed_tool", "WebFetch", "2.1.318", "2026-11-05T05:17:33Z", "s1.jsonl")])
        self.assertIn("WebFetch", text)
        self.assertIn("2.1.318", text)

    def test_half_written_last_line_waits(self):
        cr.watch([self.home])
        with open(self.path, "a") as fh:
            fh.write('{"type":"half')
        self.assertEqual(cr.watch([self.home]), [])
        with open(self.path, "a") as fh:
            fh.write('-written"}\n')
        self.assertEqual([w for k, w, *_ in cr.watch([self.home])], ["half-written"])


class ReportTest(unittest.TestCase):
    def test_report_goes_to_the_maintainers_own_channel_as_the_maintainer(self):
        from rooms import dispatch
        sent = []
        def call(method, path, **kw):
            if path == "/api/overview":
                return {"globals": {"m": {"kind": "maintainer"}, "r": {"kind": "resident"}},
                        "rooms": [{"room_id": "R1"}, {"room_id": "R10", "desk": "m"}, {"room_id": "R11", "desk": "r"}]}
            sent.append((path, kw))
        with mock.patch.object(dispatch, "call", call):
            dispatch.report_changes("變動")
        self.assertEqual(sent, [("/api/rooms/R10/post", {"text": "變動", "as": "m"})])


class CodexCreatorTest(unittest.TestCase):
    def test_creator_columns_are_cleared_once_shared_and_can_be_restored(self):
        tmp = tempfile.mkdtemp()
        shared, a, b = (os.path.join(tmp, n) for n in ("shared", "a", "b"))
        for d in (shared, a, b):
            os.makedirs(d)
        for d in (a, b):
            open(os.path.join(d, "config.toml"), "w").write(f'model = "x"\nsqlite_home = "{shared}"\n')
        import sqlite3
        db = os.path.join(shared, "state_5.sqlite")
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE threads (id TEXT, creator_user_id TEXT, creator_account_id TEXT)")
        con.executemany("INSERT INTO threads VALUES (?,?,?)", [("t1", "u1", "acc1"), ("t2", "u2", "acc2"), ("t3", None, None)])
        con.commit(); con.close()
        with mock.patch.object(cr, "STATE_DIR", os.path.join(tmp, "state")):
            self.assertEqual(cr.codex_databases([a, b]), [db])                    # 共用的同一份只算一次
            self.assertEqual(cr.clear_codex_creators([a, b], log=lambda *x: None), 2)
            self.assertEqual(cr.clear_codex_creators([a, b], log=lambda *x: None), 0)
            con = sqlite3.connect(db)
            self.assertEqual(con.execute("SELECT count(*) FROM threads WHERE creator_account_id IS NOT NULL").fetchone()[0], 0)
            con.close()
            with mock.patch.dict(os.environ, {"ROOMS_CLEAR_CODEX_CREATOR": "0"}):
                self.assertEqual(cr.clear_codex_creators([a, b], log=lambda *x: None), 0)
            cr.restore_codex_creators()
            con = sqlite3.connect(db)
            self.assertEqual(con.execute("SELECT creator_account_id FROM threads WHERE id='t2'").fetchone()[0], "acc2")
            con.close()


class CodexMetaTest(unittest.TestCase):
    def test_account_fields_leave_the_session_file_but_not_while_open(self):
        tmp = tempfile.mkdtemp()
        home = os.path.join(tmp, "codex")
        os.makedirs(os.path.join(home, "sessions", "2026", "12"))
        path = os.path.join(home, "sessions", "2026", "12", "rollout-x.jsonl")
        meta = {"timestamp": "t", "type": "session_meta", "payload": {"id": "x", "cwd": "/w", "account_scoped": True,
                                                                     "creator_user_id": "u", "creator_account_id": "a"}}
        with open(path, "w") as fh:
            fh.write(json.dumps(meta, separators=(",", ":")) + "\n" + '{"type":"response_item","payload":{}}\n')
        old = time.time() - 3600
        os.utime(path, (old, old))
        with mock.patch.object(cr, "STATE_DIR", os.path.join(tmp, "state")):
            with mock.patch.object(cr, "_open_files", return_value={path}):
                self.assertEqual(cr.strip_codex_meta([home], log=lambda *a: None), 0)     # 有程式開著：不動
            with mock.patch.object(cr, "_open_files", return_value=set()):
                self.assertEqual(cr.strip_codex_meta([home], log=lambda *a: None), 1)
                self.assertEqual(cr.strip_codex_meta([home], log=lambda *a: None), 0)     # 沒變就不再讀
        lines = open(path).read().splitlines()
        payload = json.loads(lines[0])["payload"]
        self.assertEqual(payload, {"id": "x", "cwd": "/w"})
        self.assertEqual(lines[1], '{"type":"response_item","payload":{}}')
        self.assertEqual(int(os.stat(path).st_mtime), int(old))


class RemoteControlMemoryTest(unittest.TestCase):
    def test_stripped_bridge_session_is_still_known(self):
        tmp = tempfile.mkdtemp()
        proj = os.path.join(tmp, "projects", "-w")
        os.makedirs(proj)
        rc = os.path.join(proj, "s-rc.jsonl")
        plain = os.path.join(proj, "s-plain.jsonl")
        open(rc, "w").write('{"type":"user"}\n{"type":"bridge-session","sessionId":"s-rc"}\n{"type":"session-owner"}\n')
        open(plain, "w").write('{"type":"user"}\n{"type":"session-owner"}\n')
        old = time.time() - 3600
        for p in (rc, plain):
            os.utime(p, (old, old))
        with mock.patch.object(cr, "STATE_DIR", os.path.join(tmp, "state")):
            self.assertEqual(cr.strip_file(rc, lambda s: False), 2)
            self.assertEqual(cr.strip_file(plain, lambda s: False), 1)
            self.assertNotIn("bridge-session", open(rc).read())
            self.assertTrue(cr.had_remote_control("s-rc"))
            self.assertFalse(cr.had_remote_control("s-plain"))
            # 記清單之前就清過的：從備份補登
            os.remove(os.path.join(tmp, "state", cr.RC_FILE))
            self.assertTrue(cr.had_remote_control("s-rc"))
            self.assertFalse(cr.had_remote_control("s-plain"))


def _account(folder, acc, org):
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, ".claude.json"), "w") as fh:
        json.dump({"oauthAccount": {"accountUuid": acc, "organizationUuid": org}}, fh)


class ClaimTest(unittest.TestCase):
    """換帳號接回：不刪帳號紀錄，開視窗前改寫成這次要開的帳號。"""
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.main = os.path.join(self.tmp, ".claude")
        self.second = os.path.join(self.tmp, ".claude-two")
        _account(self.tmp, "acc-main", "org-main")            # 預設的 ~/.claude 把設定放在家目錄
        os.makedirs(self.main)
        _account(self.second, "acc-twoo", "org-twoo")
        self.path = os.path.join(self.tmp, "s1.jsonl")
        with open(self.path, "w") as fh:
            fh.write(TALK + OWNER.replace("aaaa", "acc-twoo") + TALK + BRIDGE.replace("aaaa", "acc-twoo") + TALK)
        old = time.time() - 3600
        os.utime(self.path, (old, old))
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop("ROOMS_ACCOUNT_SWITCH", None)

    def tearDown(self):
        self.env.stop()

    def test_reads_each_folders_account(self):
        self.assertEqual(cr.account_of(self.main), ("acc-main", "org-main"))
        self.assertEqual(cr.account_of(self.second), ("acc-twoo", "org-twoo"))

    def test_every_owner_line_becomes_the_opening_account_and_nothing_is_removed(self):
        self.assertEqual(cr.claim(self.path, self.main, [self.main, self.second]), 2)
        lines = open(self.path).read().splitlines()
        self.assertEqual(len(lines), 5)
        self.assertEqual(json.loads(lines[1])["accountUuid"], "acc-main")
        self.assertEqual(json.loads(lines[3])["ownerAccountUuid"], "acc-main")
        self.assertEqual(json.loads(lines[3])["bridgeSessionId"], "cse_1")
        self.assertEqual(lines[0], TALK.strip())
        self.assertLess(os.path.getmtime(self.path), time.time() - 3000)        # 不改修改時間

    def test_one_account_leaves_records_alone_unless_forced(self):
        self.assertEqual(cr.claim(self.path, self.main, [self.main]), 0)
        self.assertIn("acc-twoo", open(self.path).read())
        with mock.patch.dict(os.environ, {"ROOMS_ACCOUNT_SWITCH": "1"}):
            self.assertEqual(cr.claim(self.path, self.main, [self.main]), 2)
        with mock.patch.dict(os.environ, {"ROOMS_ACCOUNT_SWITCH": "0"}):
            self.assertEqual(cr.claim(self.path, self.second, [self.main, self.second]), 0)


class RepairTest(unittest.TestCase):
    def test_puts_lines_back_and_drops_the_blank_remote_control_link(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "s1.jsonl")
        with open(path, "w") as fh:
            fh.write(TALK + OWNER + TALK + BRIDGE + TALK)
        old = time.time() - 3600
        os.utime(path, (old, old))
        with mock.patch.object(cr, "STATE_DIR", os.path.join(tmp, "state")), \
                mock.patch.dict(os.environ, {"ROOMS_CLEAR_SESSION_OWNER": "1"}):
            self.assertEqual(cr.strip_file(path, lambda s: False), 2)
            # 清空後接回：Claude Code 寫下「手機不顯示舊訊息」，並開了一個新的 RC 連線 cse_2
            note = '{"type":"system","subtype":"informational","content":"Remote Control doesn\u2019t show this conversation\u2019s earlier messages on your other devices"}\n'
            with open(path, "a") as fh:
                fh.write(note + BRIDGE.replace("cse_1", "cse_2") + TALK)
            self.assertEqual(cr.repair(path), (2, 1))
        text = open(path).read()
        self.assertIn("session-owner", text)
        self.assertIn("cse_1", text)
        self.assertNotIn("cse_2", text)


class RepairPendingTest(unittest.TestCase):
    def test_closed_conversations_with_backups_are_repaired_once_open_ones_wait(self):
        tmp = tempfile.mkdtemp()
        paths = {}
        for sid in ("s1", "s2"):
            paths[sid] = os.path.join(tmp, sid + ".jsonl")
            with open(paths[sid], "w") as fh:
                fh.write(TALK + OWNER.replace("s1", sid) + TALK)
            old = time.time() - 3600
            os.utime(paths[sid], (old, old))
        with mock.patch.object(cr, "STATE_DIR", os.path.join(tmp, "state")), \
                mock.patch.dict(os.environ, {"ROOMS_CLEAR_SESSION_OWNER": "1"}):
            for sid in paths:
                cr.strip_file(paths[sid], lambda s: False)
            self.assertEqual(cr.repair_pending(lambda s: s == "s2", paths.get, log=lambda *a: None), 1)
            self.assertIn("session-owner", open(paths["s1"]).read())
            self.assertNotIn("session-owner", open(paths["s2"]).read())
            self.assertEqual(cr.repair_pending(lambda s: False, paths.get, log=lambda *a: None), 1)
            self.assertEqual(cr.repair_pending(lambda s: False, paths.get, log=lambda *a: None), 0)
        self.assertIn("session-owner", open(paths["s2"]).read())


class RestoreKeepsTimeTest(unittest.TestCase):
    def test_putting_lines_back_keeps_the_modified_time(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "s1.jsonl")
        with open(path, "w") as fh:
            fh.write(TALK + OWNER + TALK)
        old = time.time() - 86400 * 5
        os.utime(path, (old, old))
        with mock.patch.object(cr, "STATE_DIR", os.path.join(tmp, "state")), \
                mock.patch.dict(os.environ, {"ROOMS_CLEAR_SESSION_OWNER": "1"}):
            cr.strip_file(path, lambda s: False)
            self.assertEqual(cr.repair(path), (1, 0))
        self.assertIn("session-owner", open(path).read())
        self.assertAlmostEqual(os.path.getmtime(path), old, delta=1)      # resume 清單照修改時間排，不能變成剛剛


A1, O1 = "11111111-1111-4111-8111-111111111111", "aaaaaaaa-1111-4111-8111-111111111111"
A2, O2 = "22222222-2222-4222-8222-222222222222", "bbbbbbbb-2222-4222-8222-222222222222"
C = lambda r: json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n"


def owner(acc, org):
    return C({"type": "session-owner", "accountUuid": acc, "organizationUuid": org, "sessionId": "s1"})


def bridge(acc, org):
    return C({"type": "bridge-session", "sessionId": "s1", "bridgeSessionId": "cse_1", "ownerAccountUuid": acc,
              "ownerOrganizationUuid": org})


RC_ON = C({"parentUuid": "p", "type": "system", "subtype": "bridge_status", "content": "/remote-control is active · code.claude.com/x"})
RC_OFF = C({"parentUuid": "p", "type": "system", "subtype": "local_command",
            "content": "<local-command-stdout>Remote Control disconnected.</local-command-stdout>"})
QUOTE = C({"type": "user", "message": {"role": "user", "content": "我打了 Remote Control disconnected. 跟 bridge_status 這些字"}})


class InPlaceTest(unittest.TestCase):
    """帳號改寫原地覆蓋：只動帳號欄位那幾個位元組，長度、修改時間、檔案本身（inode）都不變。"""
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.main = os.path.join(self.tmp, ".claude")
        self.second = os.path.join(self.tmp, ".claude-two")
        _account(self.tmp, A1, O1)
        os.makedirs(self.main)
        _account(self.second, A2, O2)
        self.homes = [self.main, self.second]
        self.path = os.path.join(self.tmp, "s1.jsonl")
        os.environ.pop("ROOMS_ACCOUNT_SWITCH", None)
        state = mock.patch.object(cr, "STATE_DIR", os.path.join(self.tmp, "state"))
        state.start()
        self.addCleanup(state.stop)

    def write(self, *lines):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("".join(lines))
        old = time.time() - 3600
        os.utime(self.path, (old, old))
        return open(self.path, "rb").read()

    def test_only_the_uuid_bytes_change(self):
        big = C({"type": "user", "message": {"content": "x" * 200000}})          # 長行：不留在記憶體、也不會被當成帳號紀錄
        before = self.write(TALK, owner(A2, O2), big, TALK, bridge(A2, O2), TALK)
        st = os.stat(self.path)
        with mock.patch.object(cr, "SCAN_CHUNK", 4096):                              # 欄位跨過讀取的分塊邊界也找得到
            self.assertEqual(cr.claim(self.path, self.main, self.homes), 2)
        after = open(self.path, "rb").read()
        self.assertEqual(len(after), len(before))
        diff = [i for i in range(len(before)) if before[i] != after[i]]
        allowed = set()
        for old, new in ((A2, A1), (O2, O1)):
            start = 0
            while (start := before.find(old.encode(), start)) >= 0:
                allowed.update(range(start, start + len(old)))
                start += 1
        self.assertTrue(diff and set(diff) <= allowed)
        self.assertEqual(after, before.replace(A2.encode(), A1.encode()).replace(O2.encode(), O1.encode()))
        now = os.stat(self.path)
        self.assertEqual((now.st_ino, now.st_mtime_ns), (st.st_ino, st.st_mtime_ns))   # 同一個檔、修改時間不變

    def test_quoted_owner_text_in_a_message_is_not_touched(self):
        quoted = C({"type": "user", "message": {"content": owner(A2, O2)}})
        before = self.write(quoted, owner(A2, O2))
        self.assertEqual(cr.claim(self.path, self.main, self.homes), 1)
        self.assertEqual(open(self.path, "rb").read().splitlines()[0], before.splitlines()[0])

    def test_length_mismatch_skips_the_line_and_reports_it(self):
        self.write(owner("short-acc", O2), bridge(A2, O2))
        info = cr.scan(self.path)
        changed, skipped = cr.rewrite(self.path, info, (A1, O1))
        self.assertEqual((changed, skipped), (1, [0]))
        text = open(self.path).read()
        self.assertIn("short-acc", text)
        self.assertIn(O2, text.splitlines()[0])                                     # 跳過的那行整行不動
        self.assertIn(A1, text.splitlines()[1])

    def test_scan_reads_last_owner_and_last_rc_state(self):
        self.write(owner(A1, O1), RC_ON, TALK, owner(A2, O2), RC_OFF, QUOTE)
        info = cr.scan(self.path)
        self.assertEqual(info["owner"], A2)
        self.assertFalse(info["remote_control"])                                     # 引用到同樣字的使用者訊息不算
        self.assertEqual(len(info["fields"]), 2)

    @unittest.skipUnless(hasattr(os, "POSIX_FADV_DONTNEED"), "這個系統沒有 posix_fadvise")
    def test_scan_drops_the_file_cache_where_it_can(self):
        self.write(owner(A1, O1))
        with mock.patch.object(os, "posix_fadvise") as advise:
            cr.scan(self.path)
        self.assertEqual(advise.call_args[0][1:], (0, 0, os.POSIX_FADV_DONTNEED))

    def test_without_fadvise_scan_still_works(self):
        # macOS 沒有 posix_fadvise：略過，照樣讀
        self.write(owner(A1, O1), RC_ON)
        with mock.patch.object(os, "posix_fadvise", None, create=True):
            self.assertTrue(cr.scan(self.path)["remote_control"])


class RemoteControlRuleTest(InPlaceTest):
    """開視窗帶不帶 --remote-control：同帳號照最後的 RC 狀態，換帳號不帶，沒有帳號紀錄算同帳號。"""
    def rc(self, home):
        return cr.prepare(self.path, home, self.homes, log=lambda *a: None)

    def test_same_account_rc_was_on(self):
        self.write(owner(A1, O1), RC_ON, TALK)
        got = self.rc(self.main)
        self.assertTrue(got["remote_control"] and got["same_account"])

    def test_same_account_rc_was_turned_off(self):
        self.write(owner(A1, O1), RC_ON, TALK, RC_OFF, TALK)
        self.assertFalse(self.rc(self.main)["remote_control"])

    def test_crash_leaves_rc_active_and_it_comes_back(self):
        self.write(owner(A1, O1), RC_ON, TALK, RC_OFF, RC_ON, TALK)                 # 重開 RC 後當掉：最後一筆是開著
        self.assertTrue(self.rc(self.main)["remote_control"])

    def test_switching_account_never_adds_rc_and_rewrites_after_deciding(self):
        self.write(owner(A2, O2), bridge(A2, O2), RC_ON, TALK)
        got = self.rc(self.main)
        self.assertEqual((got["remote_control"], got["same_account"], got["changed"]), (False, False, 2))
        self.assertNotIn(A2, open(self.path).read())
        # 改完之後再開就是同帳號了，但換帳號之前那個帳號開著的 RC 不算：這個帳號還沒開過 RC，不帶
        again = self.rc(self.main)
        self.assertEqual((again["same_account"], again["remote_control"]), (True, False))
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(TALK + RC_ON)                                                    # 換帳號之後自己開了 RC
        self.assertTrue(self.rc(self.main)["remote_control"])
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(RC_OFF)
        self.assertFalse(self.rc(self.main)["remote_control"])

    def test_switching_back_counts_only_rc_after_the_latest_switch(self):
        self.write(owner(A1, O1), RC_ON, TALK)
        self.assertFalse(self.rc(self.second)["remote_control"])                     # 主帳號 → 第二個
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(RC_ON)
        self.assertTrue(self.rc(self.second)["remote_control"])
        self.assertFalse(self.rc(self.main)["remote_control"])                       # 再換回主帳號：不帶
        self.assertFalse(self.rc(self.main)["remote_control"])                       # 第二個帳號開的 RC 不算主帳號的

    def test_no_owner_record_counts_as_same_account(self):
        self.write(TALK, RC_ON)
        self.assertTrue(self.rc(self.second)["remote_control"])
        self.write(TALK)
        self.assertFalse(self.rc(self.second)["remote_control"])                     # 從沒開過 RC


class PreCompactOrganizationsTest(InPlaceTest):
    """自動壓縮那一行記著壓縮前訊息的組織；跟這次登入的不一樣，Remote Control 就不顯示舊訊息，所以也要改。"""
    def test_compact_boundary_organisations_are_rewritten(self):
        compact = ('{"parentUuid":null,"type":"system","subtype":"compact_boundary","content":"Conversation compacted",'
                   '"compactMetadata":{"trigger":"auto","preCompactOrganizations":["%s"]},"uuid":"u1"}\n' % O1)
        quoted = '{"type":"user","message":{"content":"\\"preCompactOrganizations\\":[\\"%s\\"]"}}\n' % O1
        before = self.write(owner(A1, O1), compact, quoted, TALK)
        os.environ["ROOMS_ACCOUNT_SWITCH"] = "1"
        cr.prepare(self.path, self.second, self.homes, log=lambda *a: None)
        lines = open(self.path).read().splitlines()
        self.assertEqual(json.loads(lines[1])["compactMetadata"]["preCompactOrganizations"], [O2])
        self.assertIn(O1, lines[2])                        # 對話內容裡引用到的同樣文字不動
        self.assertEqual(len(open(self.path, "rb").read()), len(before))


class DetachOnSwitchTest(InPlaceTest):
    """換帳號開：不讓 Claude Code 自己接回舊帳號的 RC 連線（那條不補舊訊息），要開的帳號設定裡記的這條連線也拿掉。"""
    def conf(self, home):
        return os.path.join(home, ".claude.json")

    def set_links(self, home, links):
        path = self.conf(home)
        data = json.load(open(path))
        data.update(remoteControlChosenLinks=links, replBridgePlaceholders={l: {"pid": 1} for l in links}, keep="me")
        json.dump(data, open(path, "w"))

    def test_switching_removes_every_rc_record_and_forgets_the_link_in_the_new_account(self):
        cmd = C({"type": "system", "subtype": "local_command", "content": "<command-name>/remote-control</command-name>"})
        out = C({"type": "system", "subtype": "local_command", "content": "<local-command-stdout></local-command-stdout>"})
        note = C({"type": "system", "subtype": "informational", "content": "Remote Control doesn't show this conversation's earlier messages on your other devices, because"})
        other = C({"type": "system", "subtype": "local_command", "content": "<local-command-stdout>ok</local-command-stdout>"})
        self.write(owner(A1, O1), bridge(A1, O1), RC_ON, note, TALK, cmd, out, RC_OFF, other, TALK)
        self.set_links(self.second, ["cse_1", "cse_other"])
        os.environ["ROOMS_ACCOUNT_SWITCH"] = "1"
        got = cr.prepare(self.path, self.second, self.homes, log=lambda *a: None)
        self.assertFalse(got["remote_control"])
        text = open(self.path).read()
        for gone in ("bridge-session", "bridge_status", "earlier messages", "/remote-control", "disconnected"):
            self.assertNotIn(gone, text)
        self.assertEqual(text.count('"hi"'), 2)
        self.assertIn("ok", text)                                   # 別的指令的輸出不動
        self.assertIn(A2, text)                                     # 帳號已改成新帳號
        data = json.load(open(self.conf(self.second)))
        self.assertEqual(data["remoteControlChosenLinks"], ["cse_other"])
        self.assertEqual(list(data["replBridgePlaceholders"]), ["cse_other"])
        self.assertEqual(data["keep"], "me")
        saved = glob.glob(os.path.join(cr.STATE_DIR, "rc-strip", "*.removed.json"))
        cr.restore(saved[0])                                        # 拿掉的行放得回去
        self.assertIn("bridge-session", open(self.path).read())
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(RC_ON)
        cr.strip_rc(self.path)
        self.assertTrue(cr.prepare(self.path, self.second, self.homes, log=lambda *a: None)["same_account"])

    def test_switching_keeps_the_conversation_chain_whole(self):
        # Claude Code 把下一則訊息接在 RC 的 system 行後面；整行拿掉後要改接到它的 parent，鏈才不會斷
        # （2026-12-22：斷了的對話 resume 只載到斷點之後，340、355 都一樣）
        U = lambda n: f"{n:08d}-0000-4000-8000-000000000000"
        first = C({"parentUuid": None, "uuid": U(1), "type": "user", "message": {"role": "user", "content": "一"}})
        answer = C({"parentUuid": U(1), "uuid": U(2), "type": "assistant", "message": {"role": "assistant", "content": "好"}})
        cmd = C({"parentUuid": U(2), "uuid": U(3), "type": "system", "subtype": "local_command",
                 "content": "<command-name>/remote-control</command-name>"})
        out = C({"parentUuid": U(3), "uuid": U(4), "type": "system", "subtype": "local_command",
                 "content": "<local-command-stdout></local-command-stdout>"})
        on = C({"parentUuid": U(4), "uuid": U(5), "type": "system", "subtype": "bridge_status",
                "content": "/remote-control is active · code.claude.com/x"})
        quoted = '\\"parentUuid\\":\\"' + U(5) + '\\"'
        second = C({"parentUuid": U(5), "uuid": U(6), "type": "user", "message": {"role": "user", "content": "二 " + quoted}})
        boundary = C({"parentUuid": None, "logicalParentUuid": U(5), "uuid": U(7), "type": "system", "subtype": "compact_boundary"})
        before = self.write(owner(A1, O1), bridge(A1, O1), first, answer, cmd, out, on, second, boundary)
        os.environ["ROOMS_ACCOUNT_SWITCH"] = "1"
        cr.prepare(self.path, self.second, self.homes, log=lambda *a: None)
        rows = [json.loads(l) for l in open(self.path, encoding="utf-8")]
        have = {r.get("uuid") for r in rows}
        for r in rows:                                              # 每一行的 parent 都找得到
            for key in ("parentUuid", "logicalParentUuid"):
                self.assertTrue(r.get(key) is None or r[key] in have, (key, r))
        by = {r.get("uuid"): r for r in rows}
        self.assertEqual(by[U(6)]["parentUuid"], U(2))             # 連續拿掉三行，一路接回回答
        self.assertEqual(by[U(7)]["logicalParentUuid"], U(2))
        self.assertIn(U(5), by[U(6)]["message"]["content"])         # 訊息內文裡的字不動
        saved = glob.glob(os.path.join(cr.STATE_DIR, "rc-strip", "*.removed.json"))
        cr.restore(saved[0])
        restored = open(self.path, "rb").read()
        self.assertEqual(restored.replace(A2.encode(), A1.encode()).replace(O2.encode(), O1.encode()), before)

    def test_same_account_leaves_the_connection_alone(self):
        before = self.write(owner(A1, O1), bridge(A1, O1), RC_ON, TALK)
        os.environ["ROOMS_ACCOUNT_SWITCH"] = "1"
        cr.prepare(self.path, self.main, self.homes, log=lambda *a: None)
        self.assertEqual(open(self.path, "rb").read(), before)

    def test_same_account_keeps_rc_after_a_switch(self):
        self.write(owner(A1, O1), bridge(A1, O1), RC_ON, TALK)
        os.environ["ROOMS_ACCOUNT_SWITCH"] = "1"
        cr.prepare(self.path, self.second, self.homes, log=lambda *a: None)      # 換到第二個帳號：拿光
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(C({"type": "bridge-session", "sessionId": "s1", "bridgeSessionId": "cse_2"}) + RC_ON)   # 在新帳號開了 RC
        self.assertTrue(cr.prepare(self.path, self.second, self.homes, log=lambda *a: None)["remote_control"])


class CredentialOrgTest(unittest.TestCase):
    """對話裡記著每次登入用的組織；混著別的帳號的組織時，新開的 RC 連線不同步舊訊息，所以也要改。"""
    def test_login_organisation_is_rewritten_too(self):
        tmp = tempfile.mkdtemp()
        main = os.path.join(tmp, ".claude")
        os.makedirs(main)
        _account(tmp, "acc-main", "org-main")
        path = os.path.join(tmp, "s1.jsonl")
        org = '{"parentUuid":null,"attachment":{"type":"credential_org","organizationUuid":"org-twoo"},"type":"attachment"}\n'
        quoted = '{"type":"user","message":{"content":"\\"type\\":\\"credential_org\\",\\"organizationUuid\\":\\"org-twoo\\""}}\n'
        with open(path, "w") as fh:
            fh.write(TALK + org + quoted + TALK)
        with mock.patch.dict(os.environ, {"ROOMS_ACCOUNT_SWITCH": "1"}):
            cr.claim(path, main, [main])
        lines = open(path).read().splitlines()
        self.assertEqual(json.loads(lines[1])["attachment"]["organizationUuid"], "org-main")
        self.assertIn("org-twoo", lines[2])                 # 對話內容裡引用到的同樣文字不動
