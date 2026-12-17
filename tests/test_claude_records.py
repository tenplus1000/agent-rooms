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

    def tearDown(self):
        self.p.stop()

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
