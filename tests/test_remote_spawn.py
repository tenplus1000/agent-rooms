"""雲端成員附使用者原話申請開成員：核心查原話、判官判意思，准了由本機轉送程式代開；本機成員照舊直接 room spawn。"""

import datetime
import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

from rooms import dispatch
from rooms.core import Core, RoomError
from rooms.identity import USER
from rooms.server import make_handler


def now_iso(ago=0):
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=ago)).isoformat(timespec="seconds")


QUOTE = "你開一個 Codex 去把 K6 的資料抓下來做成圖表"


class RemoteSpawnCoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.core = Core(self._tmp.name)
        self.core.register("s-local", "claude", "本機")
        self.core.register("cloud-x", "claude", "雲端")
        self.core.register("s-other", "codex", "旁人")
        self.core.issue_key(USER, "cloud-x")                     # 有遠端鑰匙＝雲端成員
        self.room = self.core.create_room(USER, "工作房")["room_id"]
        for sid in ("s-local", "cloud-x", "s-other"):
            self.core.move(USER, sid, self.room)
        self.core.set_owner(USER, self.room, "cloud-x")

    def tearDown(self):
        self._tmp.cleanup()

    def upload(self, text=QUOTE, ago=60):
        self.core.turn_put("cloud-x", text, said_at=now_iso(ago), msg_id=f"m{ago}{len(text)}")

    def ask(self, actor="cloud-x", quote=QUOTE, **kw):
        return self.core.spawn_request(actor, self.room, kw.pop("name", "畫圖"), "把 K6 做成圖表", "抓 K6 的資料畫圖", quote, **kw)

    def notices(self):
        return [e for e in self.core.events[self.room] if e["type"] == "notice"]

    def test_quote_found_and_judged_yes_is_approved(self):
        self.upload()
        with mock.patch("rooms.judge.spawn", return_value=(0.9, None)) as judged:
            req = self.ask(account="acct-b")
        self.assertEqual(req["status"], "approved")
        self.assertEqual((req["by"], req["name"], req["account"]), ("cloud-x", "畫圖", "acct-b"))
        self.assertEqual(req["quote"]["source"], "uploaded")
        state = judged.call_args[0][1]
        self.assertIn(QUOTE, state)
        self.assertIn("抓 K6 的資料畫圖", state)
        self.assertIn("別的職位", state)                          # 判官知道「常駐」「維修」是職位，叫的是別人
        self.assertIn("「常駐」", state)
        self.assertIn("通過", self.notices()[-1]["text"])
        self.assertIn(req["id"], self.core.state["spawn_requests"])
        rows = [json.loads(l) for l in open(self.core.data / "spawn_requests.jsonl", encoding="utf-8")]
        self.assertTrue(rows[-1]["ok"])

    def test_quote_not_said_is_refused_and_logged_in_room(self):
        self.upload("今天天氣不錯，等一下再說")
        with mock.patch("rooms.judge.spawn", side_effect=AssertionError("查不到原話就不該叫判官")):
            with self.assertRaises(RoomError) as got:
                self.ask()
        self.assertEqual(got.exception.status, 403)
        self.assertIn("被擋下", self.notices()[-1]["text"])
        self.assertNotIn("spawn_requests", self.core.state)

    def test_quote_too_old_is_refused(self):
        self.upload()                                   # 核心記的是收到的時間：改成很久以前收到的
        (path,) = (self.core.data / "turns-remote" / "cloud-x").glob("*.jsonl")
        old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=self.core.HOST_MAX_AGE + 600))
        rows = [dict(json.loads(l), at=old.strftime("%Y-%m-%dT%H:%M:%S%z")) for l in open(path, encoding="utf-8")]
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        with mock.patch("rooms.judge.spawn", side_effect=AssertionError("不該叫判官")):
            with self.assertRaises(RoomError):
                self.ask()

    def test_judge_says_no_is_refused(self):
        self.upload()
        with mock.patch("rooms.judge.spawn", return_value=(0.2, None)):
            with self.assertRaises(RoomError) as got:
                self.ask()
        self.assertEqual(got.exception.status, 403)
        self.assertIn("判官", str(got.exception))
        self.assertEqual(self.notices()[-1]["quote"]["prob"], 0.2)
        self.assertNotIn("spawn_requests", self.core.state)

    def test_judge_unreachable_is_refused(self):
        self.upload()
        with mock.patch("rooms.judge.spawn", return_value=(None, "timeout")):
            with self.assertRaises(RoomError) as got:
                self.ask()
        self.assertEqual(got.exception.status, 503)

    def test_not_the_host_is_refused_before_the_quote(self):
        self.core.set_owner(USER, self.room, "s-other")
        self.upload()
        with mock.patch("rooms.judge.spawn", side_effect=AssertionError("不該叫判官")):
            with self.assertRaises(RoomError) as got:
                self.ask()
        self.assertEqual(got.exception.status, 403)

    def test_local_members_keep_using_room_spawn(self):
        """本機成員不走申請（直接 room spawn，不用原話）；這條只給雲端成員。"""
        self.core.set_owner(USER, self.room, "s-local")
        with self.assertRaises(RoomError) as got:
            self.ask("s-local")
        self.assertEqual(got.exception.status, 403)
        self.assertIn("room spawn", str(got.exception))

    def test_relayed_member_without_key_may_ask(self):
        """只能從轉送程式找的雲端成員（沒有鑰匙），由本機轉送程式代送也能申請。"""
        self.core.register("dots-y", "dots", "點")
        self.core.move(USER, "dots-y", self.room)
        self.core.set_owner(USER, self.room, "dots-y")
        self.core.turn_put("dots-y", QUOTE, said_at=now_iso(30), msg_id="q1", relay="slack")
        with mock.patch("rooms.judge.spawn", return_value=(0.9, None)):
            req = self.core.spawn_request("dots-y", self.room, "畫圖", "圖表", "畫圖", QUOTE, relay="slack")
        self.assertEqual(req["status"], "approved")

    def test_name_taken_or_missing_fields_are_refused(self):
        self.upload()
        with mock.patch("rooms.judge.spawn", return_value=(0.9, None)):
            with self.assertRaises(RoomError):
                self.ask(name="旁人")
            with self.assertRaises(RoomError):
                self.core.spawn_request("cloud-x", self.room, "新人", "", "", QUOTE)

    def test_tool_must_be_linked_to_the_room(self):
        self.upload()
        with mock.patch("rooms.judge.spawn", return_value=(0.9, None)):
            with self.assertRaises(RoomError):
                self.ask(tool_id="K9")

    def test_claim_one_at_a_time_and_done_wakes_the_requester(self):
        self.upload()
        self.upload("再開一個去整理 README 的翻譯", ago=30)
        with mock.patch("rooms.judge.spawn", return_value=(0.9, None)):
            first = self.ask()
            second = self.core.spawn_request("cloud-x", self.room, "翻譯", "整理翻譯", "整理 README 的翻譯",
                                             "再開一個去整理 README 的翻譯")
        got = self.core.spawn_claim()
        self.assertEqual(got["id"], first["id"])
        self.assertEqual(self.core.spawn_claim()["id"], second["id"])
        self.assertIsNone(self.core.spawn_claim())
        event = self.core.spawn_done(first["id"], True, "額度 10%", session="th-1", account="acct-b")
        self.assertEqual(event["wake"], ["cloud-x"])
        self.assertIn("已替 雲端 開好新成員「畫圖」", event["text"])
        self.assertEqual(self.core.state["spawn_requests"][first["id"]]["status"], "done")
        with self.assertRaises(RoomError):
            self.core.spawn_done(first["id"], True)                # 同一筆不能回報兩次
        event = self.core.spawn_done(second["id"], False, "沒有這個帳號")
        self.assertIn("沒開成", event["text"])

    def test_claimed_but_never_reported_is_marked_failed_not_reopened(self):
        self.upload()
        with mock.patch("rooms.judge.spawn", return_value=(0.9, None)):
            req = self.ask()
        self.core.spawn_claim()
        self.core.state["spawn_requests"][req["id"]]["claimed"] -= self.core.SPAWN_STALE + 1
        self.assertIsNone(self.core.spawn_claim())
        self.assertEqual(self.core.state["spawn_requests"][req["id"]]["status"], "failed")
        self.assertIn("沒有回報", self.notices()[-1]["text"])


class RemoteSpawnServerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.core = Core(self._tmp.name)
        self.core.register("cloud-x", "claude", "雲端")
        self.key = self.core.issue_key(USER, "cloud-x")["key"]
        self.room = self.core.create_room(USER, "工作房")["room_id"]
        self.core.move(USER, "cloud-x", self.room)
        self.core.set_owner(USER, self.room, "cloud-x")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core, remote=True))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def http(self, path, **params):
        import urllib.error
        import urllib.request
        req = urllib.request.Request(self.base + path, data=json.dumps(params).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.key}"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def test_remote_member_uploads_words_then_asks(self):
        self.assertEqual(self.http("/api/turns", text=QUOTE, said_at=now_iso(60), msg_id="m1")[0], 200)
        with mock.patch("rooms.judge.spawn", return_value=(0.9, None)):
            status, got = self.http(f"/api/rooms/{self.room}/spawn", name="畫圖", role="圖表", text="畫圖", quote=QUOTE,
                                    **{"as": "別人"})
        self.assertEqual(status, 200, got)
        self.assertEqual(got["result"]["by"], "cloud-x")             # 身分照鑰匙，不照 as

    def test_remote_cannot_touch_the_spawn_queue(self):
        self.assertEqual(self.http("/api/spawn_queue/claim")[0], 403)
        self.assertEqual(self.http("/api/spawn_queue/done", id="S1", ok=True)[0], 403)


class DispatchSpawnTest(unittest.TestCase):
    """本機轉送程式代開：用 cli.spawn 同一套，身分是申請的人。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.patches = [mock.patch.dict(os.environ, {"ROOMS_DATA_DIR": self._tmp.name}),
                        mock.patch.dict(dispatch.CLAUDE_NAMES, {"claude2": "/h/c2"}, clear=True),
                        mock.patch.dict(dispatch.NAMES, {"/h/xb": "acct-b"}, clear=True)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self._tmp.cleanup()

    def req(self, **kw):
        return {"id": "S1", "room_id": "R3", "by": "cloud-x", "name": "畫圖", "role": "圖表", "text": "畫圖",
                "account": None, "model": None, "repo": None, **kw}

    def test_spawns_in_the_room_folder_as_the_requester(self):
        from rooms import cli
        with mock.patch.object(cli, "spawn", return_value={"spawned": "th-1", "account": "acct-b", "notes": ["額度 10%"]}) as sp:
            ok, detail, result = dispatch.run_spawn(self.req(account="acct-b", model="gpt-5.6-sol"))
        self.assertTrue(ok)
        self.assertEqual(detail, "額度 10%")
        args = sp.call_args[0]
        self.assertEqual(args[:5], ("cloud-x", "R3", "畫圖", "圖表", "畫圖"))
        self.assertEqual(args[5], os.path.join(self._tmp.name, "files", "R3"))
        self.assertTrue(os.path.isdir(args[5]))
        self.assertEqual(args[6:], ("acct-b", "gpt-5.6-sol"))

    def test_uses_the_linked_repo(self):
        from rooms import cli
        with mock.patch.object(cli, "spawn", return_value={"spawned": "th-1", "account": "claude2", "notes": []}) as sp:
            dispatch.run_spawn(self.req(repo="/some/repo", account="claude2"))
        self.assertEqual(sp.call_args[0][5], "/some/repo")

    def test_unknown_account_or_cli_refusal_is_reported(self):
        from rooms import cli
        with mock.patch.object(cli, "spawn", side_effect=AssertionError("不該開")):
            ok, detail, _ = dispatch.run_spawn(self.req(account="nobody"))
        self.assertFalse(ok)
        self.assertIn("nobody", detail)
        with mock.patch.object(cli, "spawn", side_effect=SystemExit("只有使用者、全域角色或房間負責人能開新成員")):
            ok, detail, _ = dispatch.run_spawn(self.req())
        self.assertFalse(ok)
        self.assertIn("負責人", detail)


if __name__ == "__main__":
    unittest.main()


class ClaudeModelPicksClaudeAccountTest(unittest.TestCase):
    """只寫了 Claude 的模型名（haiku…）、沒寫帳號：開 Claude 成員，不要拿去問 Codex 帳號有沒有這個模型。"""

    def run_spawn(self, account, model):
        from rooms import cli
        seen = {}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(cli, "spawn_allowed", return_value={"name": "房"}), \
                mock.patch.object(cli, "call", return_value={"free": True}), \
                mock.patch.dict(dispatch.CLAUDE_NAMES, {"cl-a": "/h/cl"}, clear=True), \
                mock.patch.object(dispatch, "spawn_claude", side_effect=lambda *a: seen.setdefault("claude", a) and (_ for _ in ()).throw(SystemExit("停"))), \
                mock.patch.object(dispatch, "spawn", side_effect=lambda *a: seen.setdefault("codex", a) and (_ for _ in ()).throw(SystemExit("停"))):
            with self.assertRaises(SystemExit):
                cli.spawn("x", "R1", "新人", "做事", "派工", tmp, account, model)
        return seen

    def test_claude_model_without_account_opens_claude(self):
        seen = self.run_spawn(None, "haiku")
        self.assertIn("claude", seen)
        self.assertEqual(seen["claude"][1:3], ("cl-a", "haiku"))

    def test_codex_model_without_account_still_opens_codex(self):
        self.assertIn("codex", self.run_spawn(None, "gpt-6-luna"))
        self.assertIn("codex", self.run_spawn(None, None))
