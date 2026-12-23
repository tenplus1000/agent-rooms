import io
import json
import os
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from rooms import cli, quota


class QuotaTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        for d, login in ((".claude", ".credentials.json"), (".claude-work", ".credentials.json"), (".codex", "auth.json")):
            (self.home / d).mkdir()
            (self.home / d / login).write_text("{}")
        (self.home / ".codex-empty").mkdir()                          # 沒登入的不算
        self.cfg = self.home / "accounts.json"
        self.p = [mock.patch.object(Path, "home", return_value=self.home), mock.patch.object(quota, "CONFIG", self.cfg),
                  mock.patch.dict(os.environ, {"ROOMS_CLAUDE_HOMES": "", "ROOMS_CODEX_HOMES": ""})]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()

    def test_each_machine_finds_its_own_accounts_and_can_add_more(self):
        self.assertEqual(sorted((a["name"], a["kind"]) for a in quota.accounts()),
                         [("claude", "claude"), ("claude-work", "claude"), ("codex", "codex")])
        quota.upsert({"name": "朋友的", "kind": "codex", "home": str(self.home / ".codex-empty"), "warn": "70"})
        rows = {a["name"]: a for a in quota.accounts()}
        self.assertEqual(rows["朋友的"]["warn"], 70)
        self.assertTrue(self.cfg.exists())
        quota.remove("朋友的")
        self.assertNotIn("朋友的", {a["name"] for a in quota.accounts()})
        with self.assertRaises(ValueError):
            quota.upsert({"name": "x", "kind": "別的", "home": "/tmp"})

    def test_line_flags_the_warning_threshold(self):
        row = {"name": "c", "kind": "codex", "warn": 80, "usage": {"five_hours": {"used": 82, "resets_at": None},
                                                                     "week": {"used": 10, "resets_at": None}}}
        self.assertIn("到提醒線", quota.line(row))
        row["usage"]["five_hours"]["used"] = 40
        self.assertNotIn("到提醒線", quota.line(row))


class SpawnNotesTest(unittest.TestCase):
    def test_reminds_but_never_blocks(self):
        # 同帳號已經 2 個在跑、額度到提醒線、名字是別人的開頭：都只是提醒
        rows = [{"name": "codex", "kind": "codex", "warn": 80, "running": 2, "running_names": ["標1", "標2"],
                 "usage": {"five_hours": {"used": 85}, "week": {"used": 5}}}]
        room = {"members": [{"name": "評分員D"}, {"name": "主持"}]}
        with mock.patch.object(cli, "accounts_now", return_value=rows):
            notes = cli.spawn_notes(room, "評分員", "codex", "/nonexistent", False, None)
        text = "\n".join(notes)
        self.assertIn("已經有 2 個成員在跑", text)
        self.assertIn("提醒線", text)
        self.assertIn("一個是另一個的開頭", text)
        self.assertIn("沒指定 --model", text)


class UsageCacheTest(unittest.TestCase):
    """用量網址會限流：所有程式共用一份結果，被擋時照舊顯示上次的數字，等一段時間再試。"""
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.p = mock.patch.object(quota, "CACHE", self.dir / "usage.json")
        self.p.start()
        self.acct = {"name": "c", "kind": "claude", "home": str(self.dir / "c")}

    def tearDown(self):
        self.p.stop()

    def test_cached_then_rate_limited_keeps_last_numbers_and_backs_off(self):
        ok = {"five_hours": {"used": 30, "resets_at": None}, "week": {"used": 5, "resets_at": None}}
        calls = []
        with mock.patch.object(quota, "_claude", side_effect=lambda h: calls.append(h) or dict(ok)):
            self.assertEqual(quota.usage(self.acct)["five_hours"]["used"], 30)
            quota.usage(self.acct)                                    # 10 分鐘內：不重問
        self.assertEqual(len(calls), 1)
        with mock.patch.object(quota, "_claude", side_effect=lambda h: calls.append(h) or {"error": "x", "limited": True}):
            got = quota.usage(self.acct, force=True)
            self.assertEqual(got["five_hours"]["used"], 30)          # 被擋：數字還在
            self.assertIn("查太頻繁", got["stale"])
            quota.usage(self.acct, force=True)                        # 等待時間內按 ↻ 也不再問
        self.assertEqual(len(calls), 2)
        self.assertIn("查太頻繁", quota.line({"name": "c", "kind": "claude", "usage": got}))

    def test_finds_claude_even_without_it_on_path(self):
        # 本機小幫手是系統服務，PATH 沒有 ~/.local/bin：換新通行碼要自己找得到 claude
        fake = self.dir / ".local" / "bin" / "claude"
        fake.parent.mkdir(parents=True)
        fake.write_text("#!/bin/sh\n"); fake.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin", "ROOMS_CLAUDE_BIN": "", "HOME": str(self.dir)}):
            self.assertEqual(quota.claude_bin(), str(fake))

    def test_expired_token_is_renewed_by_claude_not_reported_as_logged_out(self):
        import time
        home = self.dir / "c"
        home.mkdir()
        creds = home / ".credentials.json"
        creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "old", "expiresAt": (time.time() - 3600) * 1000}}))

        def renew(h):
            creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "new", "expiresAt": (time.time() + 8 * 3600) * 1000}}))
            return True
        seen = []

        class Resp:
            def __init__(self, req):
                seen.append(req.get_header("Authorization"))
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return json.dumps({"five_hour": {"utilization": 12}, "seven_day": {"utilization": 3}}).encode()
        with mock.patch.object(quota, "_claude_refresh", side_effect=renew) as r, \
                mock.patch.object(quota.urllib.request, "urlopen", side_effect=lambda req, timeout: Resp(req)):
            got = quota.usage(self.acct)
        r.assert_called_once()
        self.assertEqual(seen, ["Bearer new"])
        self.assertEqual(got["five_hours"]["used"], 12)

    def test_refresh_falls_back_to_a_tiny_request_when_auth_status_does_not_renew(self):
        # 2.1.33x 起 `claude auth status` 不再換新通行碼：要改送一則最小的請求讓 claude 自己換新
        import time
        home = self.dir / "c2"
        home.mkdir()
        creds = home / ".credentials.json"
        creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "old", "expiresAt": (time.time() - 3600) * 1000}}))
        calls = []

        def fake_run(cmd, env=None, **kw):
            calls.append(cmd[1:])
            if "-p" in cmd:
                creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "new", "expiresAt": (time.time() + 8 * 3600) * 1000}}))
        with mock.patch.object(quota, "claude_bin", return_value="claude"), \
                mock.patch.object(quota.subprocess, "run", side_effect=fake_run):
            self.assertTrue(quota._claude_refresh(str(home)))
        self.assertEqual(calls[0], ["auth", "status"])
        self.assertIn("-p", calls[1]); self.assertIn("--no-session-persistence", calls[1])
        self.assertIn('{"disableAllHooks":true}', calls[1])
        self.assertFalse(quota._expiring(str(home)))

    def test_refresh_stops_after_auth_status_when_it_already_renewed(self):
        import time
        home = self.dir / "c3"
        home.mkdir()
        creds = home / ".credentials.json"
        creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "old", "expiresAt": (time.time() - 3600) * 1000}}))
        calls = []

        def fake_run(cmd, env=None, **kw):
            calls.append(cmd[1:])
            creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "new", "expiresAt": (time.time() + 8 * 3600) * 1000}}))
        with mock.patch.object(quota, "claude_bin", return_value="claude"), \
                mock.patch.object(quota.subprocess, "run", side_effect=fake_run):
            quota._claude_refresh(str(home))
        self.assertEqual(calls, [["auth", "status"]])     # 換新了就不送請求，不耗額度


class LoginEndedTest(unittest.TestCase):
    """登入到期要本人重新登入，跟被限流分開：寫明怎麼登入，之後不問用量網址、不叫 claude，登入檔改了才重查。"""
    OK = {"five_hour": {"utilization": 12}, "seven_day": {"utilization": 3}}

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.home = self.root / ".claude-work"
        self.home.mkdir()
        self.acct = {"name": "claude-work", "kind": "claude", "home": str(self.home)}
        self.asked, self.ran, self.answer = [], [], 200
        self.p = [mock.patch.object(Path, "home", return_value=self.root),
                  mock.patch.object(quota, "CACHE", self.root / "usage.json"),
                  mock.patch.object(quota, "claude_bin", return_value="claude"),
                  mock.patch.object(quota.subprocess, "run", side_effect=lambda cmd, **kw: self.ran.append(cmd[1:])),
                  mock.patch.object(quota.urllib.request, "urlopen", side_effect=self.urlopen)]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()

    def urlopen(self, req, timeout):
        self.asked.append(req.get_header("Authorization"))
        if self.answer != 200:
            raise urllib.error.HTTPError(req.full_url, self.answer, "x", {}, io.BytesIO())
        return io.BytesIO(json.dumps(self.OK).encode())

    def login(self, token="tok", hours=8, **more):
        creds = dict({"accessToken": token, "expiresAt": (time.time() + hours * 3600) * 1000,
                      "refreshTokenExpiresAt": (time.time() + 30 * 86400) * 1000}, **more)
        path = self.home / ".credentials.json"
        before = path.stat().st_mtime_ns if path.exists() else 0
        path.write_text(json.dumps({"claudeAiOauth": creds}))
        os.utime(path, ns=(before + 10**9, before + 10**9))        # 每次寫都算改過

    def haiku(self):
        return [c for c in self.ran if "-p" in c]

    def assert_ended(self, got):
        self.assertIn("登入到期", got.get("error", ""), got)
        self.assertIn("CLAUDE_CONFIG_DIR=~/.claude-work claude", got["error"])
        self.assertIn("claude-work", got["error"])
        self.assertIn("/login", got["error"])
        self.assertNotIn("stale", got)

    def test_ended_login_replaces_the_rate_limit_wait_and_sends_nothing(self):
        # claude 寫下登入到期的樣子：通行碼清掉、expiresAt 0、loginEnded。快取裡還有上次的數字和被限流的等待
        now = time.time()
        quota.CACHE.write_text(json.dumps({str(self.home): {
            "good": {"five_hours": {"used": 0}, "week": {"used": 0}, "checked": now - 9 * 3600}, "fails": 11, "retry_at": now + 3600}}))
        self.login(token="", expiresAt=0, loginEnded="time_limit", refreshTokenExpiresAt=(now - 3600) * 1000)
        self.assert_ended(quota.usage(self.acct))
        self.assert_ended(quota.usage(self.acct, force=True))
        self.assertEqual((self.asked, self.ran), ([], []))
        self.login(token="new")                                      # 重新登入：不等之前的退避，馬上查
        self.assertEqual(quota.usage(self.acct)["five_hours"]["used"], 12)
        self.assertEqual(self.asked, ["Bearer new"])

    def test_each_sign_in_the_login_file_counts(self):
        for more in ({"loginEnded": "time_limit"}, {"refreshTokenExpiresAt": (time.time() - 60) * 1000}, {"accessToken": ""}):
            self.login(**more)
            self.assert_ended(quota.usage(self.acct, force=True))
        self.assertEqual((self.asked, self.ran), ([], []))

    def test_renewal_that_fails_is_tried_once_until_the_login_file_changes(self):
        self.login(token="old", hours=-1)
        self.answer = 401
        for force in (False, True, False, True):
            self.assert_ended(quota.usage(self.acct, force=force))
        self.assertEqual((len(self.haiku()), len(self.asked)), (1, 1))
        self.login(token="new")
        self.answer = 200
        self.assertEqual(quota.usage(self.acct)["five_hours"]["used"], 12)

    def test_renewal_that_marks_the_login_ended_asks_nothing(self):
        self.login(token="old", hours=-1)

        def renew(home):
            self.login(token="", expiresAt=0, loginEnded="time_limit")
            return True
        with mock.patch.object(quota, "_claude_refresh", side_effect=renew):
            self.assert_ended(quota.usage(self.acct))
        self.assertEqual(self.asked, [])

    def test_rejected_although_not_yet_expired(self):
        self.login()
        self.answer = 401
        self.assert_ended(quota.usage(self.acct))
        self.assert_ended(quota.usage(self.acct, force=True))
        self.assertEqual((len(self.haiku()), len(self.asked)), (0, 2))     # 只有第一次問了兩回（換新前後）

    def test_mac_keychain_login_has_no_file_and_is_still_not_retried(self):
        creds = {"accessToken": "old", "expiresAt": (time.time() - 3600) * 1000}
        self.answer = 401
        with mock.patch.object(quota.paths, "system", lambda: "darwin"), \
                mock.patch.object(quota, "_security", side_effect=lambda *a: json.dumps({"claudeAiOauth": creds})):
            self.assert_ended(quota.usage(self.acct))
            self.assert_ended(quota.usage(self.acct, force=True))
            self.assertEqual(len(self.haiku()), 1)
            creds.update(accessToken="new", expiresAt=(time.time() + 3600) * 1000)
            self.answer = 200
            self.assertEqual(quota.usage(self.acct)["five_hours"]["used"], 12)

    def test_real_rate_limit_still_says_checked_too_often(self):
        self.login()
        quota.usage(self.acct)
        self.answer = 429
        got = quota.usage(self.acct, force=True)
        self.assertIn("查太頻繁", got["stale"])
        self.assertEqual(got["five_hours"]["used"], 12)
        self.assertNotIn("登入到期", quota.line({"name": "claude-work", "kind": "claude", "usage": got}))
        self.assertEqual(self.ran, [])

    def test_normal_login_shows_the_numbers(self):
        self.login()
        got = quota.usage(self.acct)
        self.assertEqual((got["five_hours"]["used"], got["week"]["used"]), (12, 3))
        self.assertNotIn("error", got)
        self.assertEqual(self.ran, [])

    def test_the_command_follows_the_account_folder(self):
        def say(kind, folder):
            return quota.login_again({"name": folder.lstrip("."), "kind": kind, "home": str(self.root / folder)})
        self.assertIn("開一個 claude 視窗打 /login", say("claude", ".claude"))
        self.assertNotIn("CLAUDE_CONFIG_DIR", say("claude", ".claude"))
        self.assertTrue(say("codex", ".codex").endswith("跑 codex login"))
        self.assertIn("CODEX_HOME=~/.codex-work codex login", say("codex", ".codex-work"))

    @unittest.skipIf(os.name == "nt", "假的 codex 是 shell 腳本")
    def test_codex_login_that_ended(self):
        home = self.root / ".codex-work"
        home.mkdir()
        auth = home / "auth.json"
        auth.write_text("{}")
        acct = {"name": "codex-work", "kind": "codex", "home": str(home)}
        fake, count = self.root / "codex", self.root / "asked"
        said = "Your access token could not be refreshed because your refresh token has expired. Please log out and sign in again."
        fake.write_text("#!/bin/sh\necho x >> '%s'\nread a; read b; read c\necho '%s'\n"
                        % (count, json.dumps({"id": 2, "error": {"code": -32603, "message": said}})))
        fake.chmod(0o755)
        with mock.patch.object(quota.paths, "codex_bin", return_value=str(fake)), \
                mock.patch.object(quota.subprocess, "run", side_effect=AssertionError):
            got = quota.usage(acct)
            self.assertIn("登入到期", got["error"])
            self.assertIn("CODEX_HOME=~/.codex-work codex login", got["error"])
            quota.usage(acct)
            quota.usage(acct)
            self.assertEqual(len(count.read_text().split()), 1)          # 登入檔沒改：不再問
            os.utime(auth, ns=(10**9, 10**9))
            quota.usage(acct)
            self.assertEqual(len(count.read_text().split()), 2)


class MacTest(unittest.TestCase):
    """macOS：claude 把登入存在鑰匙圈，資料夾裡沒有 .credentials.json。"""
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        (self.home / ".claude").mkdir()
        (self.home / ".claude-work").mkdir()
        (self.home / ".claude-nobody").mkdir()                        # 鑰匙圈裡沒有它
        (self.home / ".codex").mkdir()
        (self.home / ".codex" / "config.toml").write_text('cli_auth_credentials_store = "keyring"\n')
        work = str(self.home / ".claude-work")
        import hashlib
        self.items = {"Claude Code-credentials": {"accessToken": "a", "subscriptionType": "max"},
                      "Claude Code-credentials-" + hashlib.sha256(work.encode()).hexdigest()[:8]: {"accessToken": "w"}}
        self.calls = []

        def security(*args):
            self.calls.append(args)
            item = self.items.get(args[args.index("-s") + 1])
            if item is None:
                return None
            return json.dumps({"claudeAiOauth": item}) if "-w" in args else "keychain: ...\n"
        self.p = [mock.patch.object(Path, "home", return_value=self.home), mock.patch.object(quota.paths, "system", lambda: "darwin"),
                  mock.patch.object(quota, "_security", side_effect=security),
                  mock.patch.object(quota, "CONFIG", self.home / "none.json"),
                  mock.patch.dict(os.environ, {"ROOMS_CLAUDE_HOMES": "", "ROOMS_CODEX_HOMES": "", "HOME": str(self.home)})]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()

    def test_accounts_in_the_keychain_are_found_without_reading_the_secret(self):
        self.assertEqual(sorted(a["name"] for a in quota.detect()), ["claude", "claude-work", "codex"])
        self.assertFalse(any("-w" in c for c in self.calls))         # 找帳號只看有沒有，不讀內容、不跳授權視窗

    def test_usage_reads_the_token_from_the_keychain(self):
        self.assertEqual(quota._claude_creds(str(self.home / ".claude"))["accessToken"], "a")
        self.assertEqual(quota._claude_creds(str(self.home / ".claude-work"))["accessToken"], "w")
        with self.assertRaises(OSError):
            quota._claude_creds(str(self.home / ".claude-nobody"))
        seen = {}

        class Resp:
            def __init__(self, req):
                seen["auth"] = req.headers.get("Authorization")
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return json.dumps({"five_hour": {"utilization": 12, "resets_at": "x"}, "seven_day": {"utilization": 3}}).encode()
        with mock.patch.object(quota.urllib.request, "urlopen", lambda req, timeout: Resp(req)):
            got = quota._claude(str(self.home / ".claude"))
        self.assertEqual((got["five_hours"]["used"], got["week"]["used"], got["plan"]), (12, 3, "max"))
        self.assertEqual(seen["auth"], "Bearer a")

    def test_a_file_login_still_wins_on_mac(self):
        (self.home / ".claude-nobody" / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "f"}}))
        self.assertEqual(quota._claude_creds(str(self.home / ".claude-nobody"))["accessToken"], "f")

    def test_programs_installed_by_homebrew_are_found_from_a_service(self):
        from rooms import paths
        brew = self.home / "brew"
        brew.mkdir()
        for name in ("claude", "codex"):
            (brew / name).write_text("#!/bin/sh\n"); (brew / name).chmod(0o755)
        with mock.patch.object(paths, "_BIN_DIRS", (str(brew),)), \
                mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin", "ROOMS_CLAUDE_BIN": "", "ROOMS_CODEX_BIN": ""}):
            self.assertEqual(quota.claude_bin(), str(brew / "claude"))
            self.assertEqual(paths.codex_bin(str(self.home / ".codex")), str(brew / "codex"))


if __name__ == "__main__":
    unittest.main()
