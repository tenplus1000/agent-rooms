import datetime
import json
import os
import pathlib
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from rooms import judge, keyswitch  # noqa: E402
from rooms.core import USER, RoomError  # noqa: E402
from rooms.server import serve  # noqa: E402
from tests.fakes import FakeOpenRouter  # noqa: E402
from tests.test_delivery import LiveServer  # noqa: E402

K1 = "sk-or-v1-" + "a" * 61 + "111"
K2 = "sk-or-v1-" + "b" * 61 + "222"


class KeySwitch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.dir = self.root / "conf"
        self.dir.mkdir()
        patcher = mock.patch.dict(os.environ, {"ROOMS_KEYS_DIR": str(self.dir), "ROOMS_URL": "http://127.0.0.1:9",
                                              "ROOMS_OPENROUTER_URL": "http://127.0.0.1:9"})
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.dir / "key1").write_text(K1)
        (self.dir / "key2").write_text(K2)
        self.raw = self.root / "raw.key"
        self.raw.write_text(K1)
        self.env = self.root / "app.env"
        self.env.write_text(f"NAME=x\nPOOL={K1}\nOTHER=sk-or-v1-{'c' * 61}333\n")
        self.env.chmod(0o640)
        self.flag = self.root / "restarted"
        keyswitch._status.update(at=0, rows={})
        self.targets = [{"id": "raw", "project": "甲", "path": str(self.raw), "mode": "raw"},
                        {"id": "env", "project": "乙", "path": str(self.env),
                         "restart": f"echo x >> {shlex.quote(str(self.flag))}"}]
        self.conf()

    def conf(self, **extra):
        (self.dir / "targets.json").write_text(json.dumps({"hosts": {"": {"via": []}}, "targets": self.targets, **extra}))

    def test_switch_changes_every_target_and_keeps_the_rest(self):
        got = keyswitch.switch(2)
        self.assertEqual(self.raw.read_text().strip(), K2)
        text = self.env.read_text()
        self.assertIn(f"POOL={K2}", text)
        self.assertIn("NAME=x", text)
        self.assertIn("c" * 61 + "333", text)                      # 第三把不是開關管的，不動
        self.assertEqual(self.env.stat().st_mode & 0o777, 0o640)
        self.assertTrue(all(r["ok"] for r in got["targets"]))
        self.assertEqual(self.flag.read_text().count("x"), 1)
        self.assertEqual(got["active"], "2")
        keyswitch.switch(1)
        self.assertEqual(self.raw.read_text().strip(), K1)

    def test_primary_and_backup_lines_get_opposite_keys(self):
        self.env.write_text(f"NAME=x\nPOOL={K1}\nPOOL_BACKUP={K2}\n")
        self.targets[1].update(var="POOL", backup_var="POOL_BACKUP")
        self.conf()
        rows = {r["id"]: r for r in keyswitch.switch(2)["targets"]}
        text = self.env.read_text()
        self.assertIn(f"POOL={K2}\n", text)
        self.assertIn(f"POOL_BACKUP={K1}\n", text)
        self.assertIn("NAME=x", text)
        self.assertTrue(rows["env"]["ok"])
        keyswitch.switch(1)
        text = self.env.read_text()
        self.assertIn(f"POOL={K1}\n", text)
        self.assertIn(f"POOL_BACKUP={K2}\n", text)

    def test_service_already_on_the_key_is_not_restarted(self):
        self.env.write_text(f"POOL={K2}\n")
        self.targets[1].update(var="POOL", verify={"proc": "no-such-process", "var": "X", "optional": True})
        self.conf()
        keyswitch.switch(2)
        self.assertFalse(self.flag.exists())

    def test_busy_service_is_retried_until_it_restarts(self):
        busy = self.root / "busy"
        busy.write_text("1")
        self.targets[1]["restart"] = f"test ! -e {shlex.quote(str(busy))} && echo x >> {shlex.quote(str(self.flag))}"
        self.conf()
        got = keyswitch.switch(2)
        self.assertEqual(got["pending"], [""])
        self.assertFalse(self.flag.exists())
        busy.unlink()
        keyswitch.retry_pending()
        self.assertTrue(self.flag.exists())
        self.assertEqual(keyswitch.view()["pending"], [])

    def test_view_never_contains_a_key(self):
        for got in (keyswitch.switch(2), keyswitch.view(True)):
            text = json.dumps(got)
            self.assertNotIn(K1, text)
            self.assertNotIn(K2, text)
            self.assertEqual([k["tail"] for k in got["keys"]], ["111", "222"])

    def test_restart_output_with_a_key_is_scrubbed(self):
        self.targets[1]["restart"] = f"echo {K1}; exit 3"
        self.conf()
        got = keyswitch.switch(2)
        row = next(r for r in got["targets"] if r["id"] == "env")
        self.assertFalse(row["ok"])
        self.assertIn("重啟", row["error"])
        self.assertNotIn(K1, json.dumps(got))

    def test_a_target_left_on_the_old_key_is_reported(self):
        keyswitch.switch(2)
        self.raw.write_text(K1)
        rows = {r["id"]: r for r in keyswitch.view(True)["targets"]}
        self.assertFalse(rows["raw"]["ok"])
        self.assertEqual(rows["raw"]["tails"], ["111"])
        self.assertTrue(rows["env"]["ok"])

    def test_file_without_a_known_key_is_an_error_not_a_silent_skip(self):
        self.env.write_text("NAME=x\n")
        row = next(r for r in keyswitch.switch(2)["targets"] if r["id"] == "env")
        self.assertFalse(row["ok"])
        self.assertTrue(row["error"])
        self.assertFalse(self.flag.exists())                       # 檔案沒換成就不重啟

    def test_offline_host_is_pending_then_filled_in(self):
        conf = {"hosts": {"": {"via": []}, "off": {"via": [str(self.root / "no-such-ssh")]}}, "targets": self.targets
                + [{"id": "far", "host": "off", "path": str(self.root / "far.key"), "mode": "raw"}]}
        (self.root / "far.key").write_text(K1)
        (self.dir / "targets.json").write_text(json.dumps(conf))
        with mock.patch.object(keyswitch, "_run_on", side_effect=self._offline):
            got = keyswitch.switch(2)
        self.assertEqual(got["pending"], ["off"])
        self.assertTrue(next(r for r in got["targets"] if r["id"] == "far")["offline"])
        self.assertTrue(next(r for r in got["targets"] if r["id"] == "raw")["ok"])
        conf["hosts"]["off"]["via"] = []                            # 開機了
        (self.dir / "targets.json").write_text(json.dumps(conf))
        keyswitch.retry_pending()
        self.assertEqual((self.root / "far.key").read_text().strip(), K2)
        self.assertEqual(keyswitch.view()["pending"], [])

    def _offline(self, host, module, payload, timeout):
        if host == "off":
            raise ConnectionError("連不上")
        return self._real(host, module, payload, timeout)

    _real = staticmethod(keyswitch._run_on)

    def test_scan_lists_places_outside_the_list(self):
        keyswitch.switch(1)
        tree = self.root / "tree"
        (tree / "old").mkdir(parents=True)
        (tree / "new.env").write_text(f"X={K2}\n")
        (tree / "old" / "a.bak").write_text(K1)
        (tree / "other.env").write_text(f"sk-or-v1-{'c' * 61}333")
        (tree / "listed.key").write_text(K1)
        self.targets.append({"id": "l", "path": str(tree / "listed.key"), "mode": "raw"})
        (self.dir / "targets.json").write_text(json.dumps({"hosts": {"": {"via": [], "scan": [str(tree)]}}, "targets": self.targets,
                                                           "ignore": [{"match": r"\.bak$", "why": "舊備份"}]}))
        got = keyswitch.scan()
        self.assertEqual([o["where"] for o in got["outside"]], [str(tree / "new.env")])
        outside, _ = keyswitch._outside("", {"files": {str(self.dir / "key1"): ["111"]}, "containers": []},
                                        {"targets": []}, {"111"})
        self.assertEqual(outside, [])                              # 開關自己放 key 的地方不算名單外
        self.assertEqual(got["outside"][0]["tails"], ["222"])
        self.assertEqual(got["skipped"], 1)
        self.assertNotIn(K2, json.dumps(got))

    def test_add_writes_next_slot_owner_only_and_view_shows_only_the_tail(self):
        k3 = "sk-or-v1-" + "d" * 61 + "333"
        got = keyswitch.add("備用", k3)
        path = self.dir / "key3"
        self.assertEqual(path.read_text().strip(), k3)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual([(k["slot"], k["name"], k["tail"]) for k in got["keys"]],
                         [("1", "key1", "111"), ("2", "key2", "222"), ("3", "備用", "333")])
        self.assertNotIn(k3, json.dumps(got))
        keyswitch.switch(3)                                        # 加進來的那把也切得過去
        self.assertEqual(self.raw.read_text().strip(), k3)

    def test_add_rejects_bad_duplicate_or_clashing_input(self):
        for name, key in (("x", "not-a-key"), ("x", K1), ("key2", "sk-or-v1-" + "e" * 64), ("a\nb", "sk-or-v1-" + "e" * 64)):
            with self.assertRaises(ValueError):
                keyswitch.add(name, key)
        self.assertFalse((self.dir / "key3").exists())

    def test_slots_sort_by_number(self):
        for n in range(3, 11):
            keyswitch.add("", f"sk-or-v1-{n:064d}")
        self.assertEqual([k["slot"] for k in keyswitch.view()["keys"]], [str(n) for n in range(1, 11)])

    K3 = "sk-or-v1-" + "d" * 61 + "333"

    def kept(self):
        return {p.name: p for p in self.dir.glob("replaced-*")}

    def test_replace_the_key_in_use_reaches_every_target_and_keeps_the_old_one(self):
        self.env.write_text(f"POOL={K1}\nPOOL_BACKUP={K2}\n")
        both = self.root / "both.env"
        both.write_text(f"A={K1}\nZ=1\n")
        self.targets[1].update(var="POOL", backup_var="POOL_BACKUP")
        self.targets.append({"id": "both", "project": "丙", "path": str(both)})
        self.conf()
        keyswitch.switch(1)
        got = keyswitch.replace(1, self.K3 + "\n")
        self.assertEqual((self.dir / "key1").read_text().strip(), self.K3)
        self.assertEqual((self.dir / "key1").stat().st_mode & 0o777, 0o600)
        (name, path), = self.kept().items()
        self.assertRegex(name, r"^replaced-111-\d{8}$")
        self.assertEqual((path.read_text().strip(), path.stat().st_mode & 0o777), (K1, 0o600))
        self.assertEqual(self.raw.read_text().strip(), self.K3)
        self.assertEqual(self.env.read_text(), f"POOL={self.K3}\nPOOL_BACKUP={K2}\n")
        self.assertEqual(both.read_text(), f"A={self.K3}\nZ=1\n")     # 靠舊 key 認出位置
        self.assertTrue(all(r["ok"] for r in got["targets"]), got["targets"])
        self.assertEqual((got["active"], got["pending"]), ("1", []))
        for key in (K1, K2, self.K3):
            self.assertNotIn(key, json.dumps(got))

    def test_replace_the_spare_updates_the_backup_line_only(self):
        self.env.write_text(f"POOL={K1}\nPOOL_BACKUP={K2}\n")
        self.targets[1].update(var="POOL", backup_var="POOL_BACKUP")
        self.conf()
        keyswitch.switch(1)
        got = keyswitch.replace(2, self.K3)
        self.assertEqual(self.env.read_text(), f"POOL={K1}\nPOOL_BACKUP={self.K3}\n")
        self.assertEqual(self.raw.read_text().strip(), K1)
        self.assertEqual(got["active"], "1")
        self.assertTrue(all(r["ok"] for r in got["targets"]))
        self.env.write_text(f"POOL={K1}\nPOOL_BACKUP={K2}\n")          # 有人把備用改回舊的：看得出來
        row = next(r for r in keyswitch.view(True)["targets"] if r["id"] == "env")
        self.assertFalse(row["ok"])
        self.assertIn("備用", "".join(row["problems"]))

    @unittest.skipUnless(os.path.isdir("/proc/self"), "要讀 /proc")
    def test_a_running_service_with_the_old_spare_is_restarted(self):
        child = subprocess.Popen(["sleep", "31.41"], env=dict(os.environ, POOL=K1, POOL_BACKUP=K2))
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.env.write_text(f"POOL={K1}\nPOOL_BACKUP={K2}\n")
        self.targets[1].update(var="POOL", backup_var="POOL_BACKUP", verify={"proc": "sleep 31.41", "var": "POOL"})
        self.conf()
        for _ in range(100):                                       # 等它真的換成 sleep
            if "sleep" in pathlib.Path(f"/proc/{child.pid}/cmdline").read_text():
                break
            time.sleep(0.02)
        keyswitch.switch(1)
        self.assertFalse(self.flag.exists())
        keyswitch.replace(2, self.K3)
        self.assertTrue(self.flag.exists())

    def test_replace_while_a_machine_is_off_is_filled_in_later(self):
        far = self.root / "far.env"
        far.write_text(f"A={K1}\n")
        self.targets.append({"id": "far", "project": "遠", "host": "off", "path": str(far)})
        self.conf()
        with mock.patch.object(keyswitch, "_run_on", self._offline):
            keyswitch.switch(1)
            self.assertEqual(keyswitch.replace(1, self.K3)["pending"], ["off"])
        self.assertEqual(far.read_text(), f"A={K1}\n")
        (self.dir / "targets.json").write_text(json.dumps({"hosts": {"off": {"via": []}}, "targets": self.targets}))
        keyswitch.retry_pending()
        self.assertEqual(far.read_text(), f"A={self.K3}\n")

    def test_replace_refuses_and_changes_nothing(self):
        with self.assertRaises(ValueError):                        # 還沒選過用哪一把
            keyswitch.replace(1, self.K3)
        keyswitch.switch(1)
        for slot, key in ((1, "nope"), (1, K1), (1, K2), (9, self.K3), (1, "sk-or-v1-" + "e" * 61 + "222")):
            with self.assertRaises(ValueError):
                keyswitch.replace(slot, key)
        router = FakeOpenRouter()                                  # 不認得任何 key
        self.addCleanup(router.close)
        with mock.patch.dict(os.environ, {"ROOMS_OPENROUTER_URL": router.url}), self.assertRaises(ValueError):
            keyswitch.replace(1, self.K3)
        self.assertEqual((self.dir / "key1").read_text().strip(), K1)
        self.assertEqual(self.kept(), {})
        self.assertEqual(self.raw.read_text().strip(), K1)

    def test_put_the_old_key_back_and_replace_again_the_same_day(self):
        keyswitch.switch(1)
        for key in (self.K3, K1, self.K3):
            keyswitch.replace(1, key)
        self.assertEqual(len(self.kept()), 3)                      # 每次都另存，不蓋掉
        self.assertEqual(self.raw.read_text().strip(), self.K3)

    def test_scan_still_reports_places_left_on_a_replaced_key(self):
        keyswitch.switch(1)
        tree = self.root / "tree"
        tree.mkdir()
        (tree / "x.env").write_text(f"X={K1}\n")
        self.conf(hosts={"": {"via": [], "scan": [str(tree)]}})
        keyswitch.replace(1, self.K3)
        self.assertEqual([o["tails"] for o in keyswitch.scan()["outside"]], [["111"]])

    def test_not_configured_shows_nothing(self):
        (self.dir / "key2").unlink()
        self.assertEqual(keyswitch.view(), {"configured": False})


def in_days(days):
    at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=days)
    return at.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class ExpiryAndLimit(LiveServer):
    """掃描時問 OpenRouter 每把 key 的到期日與額度，快到期就私訊使用者（真的核心、假的 OpenRouter）。"""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.router = FakeOpenRouter({K1: {"limit": None}, K2: {"limit": None}})
        self.addCleanup(self.router.close)
        env = mock.patch.dict(os.environ, {"ROOMS_KEYS_DIR": tmp.name, "ROOMS_OPENROUTER_URL": self.router.url,
                                           "ROOMS_URL": f"http://127.0.0.1:{self.server.server_address[1]}"})
        env.start()
        self.addCleanup(env.stop)
        (self.dir / "key1").write_text(K1)
        (self.dir / "key2").write_text(K2)
        (self.dir / "targets.json").write_text('{"hosts": {}, "targets": []}')
        keyswitch._status.update(at=0, rows={})
        self.core.register("s-fix", "claude", "修理")
        self.core.set_global(USER, "s-fix", "maintainer", "維修")

    def told(self):
        return [e["text"] for rows in self.core.events.values() for e in rows if e.get("dm") and e["from"] != USER]

    def test_page_shows_expiry_and_what_is_left_this_week(self):
        self.router.rows[K1] = {"limit": 10, "limit_remaining": 7.5, "limit_reset": "weekly", "usage": 90, "usage_weekly": 2.5,
                                "expires_at": in_days(100), "label": K1}
        self.router.rows[K2] = {"limit": 10, "limit_reset": "weekly", "usage": 90, "usage_weekly": 4}      # 沒給剩多少：自己算本週的
        got = {k["slot"]: k for k in keyswitch.view(True)["keys"]}
        self.assertEqual((got["1"]["limit"], got["1"]["remaining"], got["1"]["reset"]), (10, 7.5, "weekly"))
        self.assertTrue(got["1"]["expires_at"])
        self.assertEqual((got["2"]["remaining"], got["2"]["expires_at"]), (6, None))
        self.assertEqual({path for path, _ in self.router.asked}, {"/api/v1/key"})
        stored = (self.dir / "keyinfo.json").read_text() + json.dumps(got)
        for key in (K1, K2):
            self.assertNotIn(key, stored)
        self.assertEqual((self.dir / "keyinfo.json").stat().st_mode & 0o777, 0o600)

    def test_each_mark_is_told_once(self):
        self.router.rows[K1]["expires_at"] = in_days(20)
        keyswitch.scan()
        self.assertEqual(self.told(), [])
        for days, count in ((13, 1), (13, 1), (2.5, 2), (2.5, 2)):
            info = keyswitch.refresh_info()
            info[keyswitch.key_id(K1)]["expires_at"] = "2030-01-31T00:00:00Z"
            end = datetime.datetime(2030, 1, 31, tzinfo=datetime.timezone.utc).timestamp()
            keyswitch.warn_expiring(info, now=end - days * 86400)
            self.assertEqual(len(self.told()), count, days)
        self.assertIn("…111", self.told()[0])
        self.assertNotIn(K1, "".join(self.told()))
        self.assertEqual({r["dm"] for r in self.core.state["rooms"].values() if r.get("dm")}, {"s-fix"})

    def test_daily_scan_tells(self):
        self.router.rows[K2]["expires_at"] = in_days(2)
        keyswitch.scan()
        keyswitch.scan()
        self.assertEqual(len(self.told()), 1)
        self.assertIn("…222", self.told()[0])

    def test_refused_or_unreachable_key_keeps_last_known_expiry(self):
        self.router.rows[K1]["expires_at"] = in_days(50)
        keyswitch.refresh_info()
        del self.router.rows[K1]
        one = keyswitch.view(True)["keys"][0]
        self.assertTrue(one["refused"] and one["expires_at"])
        with mock.patch.dict(os.environ, {"ROOMS_OPENROUTER_URL": "http://127.0.0.1:9"}):
            two = keyswitch.view(True)["keys"][1]
        self.assertTrue(two["failed"] and two["checked_at"])

    def test_core_down_is_tried_again_next_time(self):
        self.router.rows[K1]["expires_at"] = in_days(5)
        with mock.patch.dict(os.environ, {"ROOMS_URL": "http://127.0.0.1:9"}):
            keyswitch.scan()
        self.assertEqual(self.told(), [])
        keyswitch.scan()
        self.assertEqual(len(self.told()), 1)

    def test_notice_is_for_local_programs_and_repeats_only_after_the_interval(self):
        with self.assertRaises(RoomError):
            self.core.notify_user("s-fix", "x", "a")
        self.assertTrue(self.core.notify_user(USER, "x", "a", every=100)["sent"])
        self.assertFalse(self.core.notify_user(USER, "x", "a", every=100)["sent"])
        self.core.state["notices"]["a"] -= 101
        self.assertTrue(self.core.notify_user(USER, "x", "a", every=100)["sent"])


class JudgeKeyRefused(LiveServer):
    """判官的 key 被退：私訊使用者，同一把一天一次；呼叫端拿到的錯誤跟以前一樣。"""

    def setUp(self):
        super().setUp()
        self.reply = (402, {"error": {"code": 402, "message": "Insufficient credits"}})
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                code, body = test.reply
                body = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file, self.log = pathlib.Path(tmp.name) / "k", pathlib.Path(tmp.name) / "judge.jsonl"
        self.file.write_text(K1)
        self.core.register("s-fix", "claude", "修理")
        self.core.set_global(USER, "s-fix", "maintainer", "維修")
        for patch in (mock.patch.dict(os.environ, {"ROOMS_JUDGE_URL": f"http://127.0.0.1:{server.server_address[1]}/openrouter.ai",
                                                   "ROOMS_JUDGE_KEY_FILE": str(self.file), "ROOMS_JUDGE": "on"}),
                      mock.patch.object(judge, "on_key_refused", self.core.judge_key_refused, create=True)):
            patch.start()
            self.addCleanup(patch.stop)

    def ask(self, code, message="x", **metadata):
        self.reply = (code, {"error": {"code": code, "message": message, "metadata": metadata}})
        before = set(threading.enumerate())
        got = judge.rights(str(self.log), "甲", "一則訊息")
        for thread in set(threading.enumerate()) - before:         # 通知在另一條執行緒送
            if "judge_key_refused" in thread.name:
                thread.join(5)
        self.assertIsNone(got[0])
        self.assertTrue(got[1].startswith(f"HTTPError: HTTP Error {code}"))

    def told(self):
        return [e["text"] for rows in self.core.events.values() for e in rows if e.get("dm") and e["from"] != USER]

    def test_told_once_a_day_per_key(self):
        self.ask(402)
        self.ask(401)
        self.assertEqual(len(self.told()), 1)
        self.assertIn("…111", self.told()[0])
        self.assertIn("402", self.told()[0])
        self.file.write_text(K2)                                   # 換了一把也不行：另外算
        self.ask(401)
        self.assertEqual(len(self.told()), 2)
        for once in self.core.state["notices"]:
            self.core.state["notices"][once] -= 86401
        self.ask(401)
        self.assertEqual(len(self.told()), 3)
        everything = self.log.read_text() + json.dumps(self.core.state) + "".join(self.told())
        self.assertNotIn(K1, everything)
        self.assertNotIn(K2, everything)

    def test_only_key_problems_are_told(self):
        for code in (400, 429, 500):
            self.ask(code)
        self.ask(403, "Your input was flagged")
        self.assertEqual(self.told(), [])
        self.ask(403, "Key limit exceeded (weekly limit)")
        self.assertEqual(len(self.told()), 1)

    def test_core_wires_itself_to_the_judge(self):
        with mock.patch.object(judge, "on_key_refused", None, create=True), \
                mock.patch("rooms.server.ThreadingHTTPServer") as server, tempfile.TemporaryDirectory() as tmp:
            serve(tmp)
            self.assertTrue(server.return_value.serve_forever.called)
            self.assertEqual(judge.on_key_refused.__name__, "judge_key_refused")

    def test_container_does_not_take_a_key_from_the_shell(self):
        compose = (pathlib.Path(__file__).resolve().parent.parent / "compose.yaml").read_text(encoding="utf-8")
        self.assertNotIn("OPENROUTER_API_KEY", compose)


class JudgeKeyFile(unittest.TestCase):
    def test_read_on_every_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "k"
            path.write_text("one\n")
            with mock.patch.dict(os.environ, {"ROOMS_JUDGE_KEY_FILE": str(path), "ROOMS_JUDGE_KEY": "env"}):
                self.assertEqual(judge._key(), "one")
                path.write_text("two\n")
                self.assertEqual(judge._key(), "two")
                path.unlink()
                self.assertEqual(judge._key(), "env")


if __name__ == "__main__":
    unittest.main()
