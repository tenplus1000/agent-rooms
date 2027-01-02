"""轉述使用者的話時附原話：核心逐字比對、標在訊息上；核心查無再用 HS 查；沒裝 HS 就只有核心的結果。"""
import contextlib
import importlib.util
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from rooms import cli
from rooms.core import Core, RoomError
from rooms.identity import REOPEN_MARK, USER
from rooms.server import make_handler

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("rooms_mcp_server_quotes", REPO / "adapters" / "mcp" / "server.py")
mcp = importlib.util.module_from_spec(_spec)
_env = dict(os.environ)
_spec.loader.exec_module(mcp)
os.environ.clear()
os.environ.update(_env)

# 假的 HS：跟真的一樣的介面，資料讀 data/messages.json；真的那份要自己的資料庫和套件，這裡只驗我們這一端
FAKE_STORE = '''
import json, os
ROWS = json.load(open(os.path.join(os.path.dirname(__file__), "data", "messages.json"), encoding="utf-8"))
def search(query, role="", limit=10, offset=0, sort="newest", after="", before=""):
    terms = query.strip('"').split('" "')
    hits = [r for r in ROWS if r["role"] == role and all(t in r["body"] for t in terms)
            and (not after or after <= r["timestamp"] < before)]
    hits.sort(key=lambda r: r["timestamp"], reverse=sort == "newest")
    return {"results": hits[offset:offset + limit], "next_offset": offset + limit if len(hits) > offset + limit else None}
def read_message(message_id, start=0, max_chars=30000):
    return {"text": next(r["body"] for r in ROWS if r["message_id"] == message_id), "next_start": None}
'''


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.core = Core(str(self.tmp / "data"))
        self.hs = self.tmp / "hs"
        env = {k: v for k, v in os.environ.items() if k != "ROOMS_TZ"}
        env["ROOMS_HISTORY_SEARCH"] = str(self.hs)          # 還沒建：等於沒裝
        self.patches = [mock.patch.dict(os.environ, env, clear=True)]
        for name in ("甲", "乙"):
            self.core.register(f"s-{name}-0001", "claude", name)
        self.room = self.core.create_room(USER, "工作房")["room_id"]
        for name in ("甲", "乙"):
            self.core.move(USER, f"s-{name}-0001", self.room)
        self.a, self.b = "s-甲-0001", "s-乙-0001"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.patches += [mock.patch.object(cli, "BASE", self.base), mock.patch.object(cli, "_busy", lambda actor: False)]
        for p in self.patches:
            p.start()
        os.environ["ROOMS_URL"] = self.base

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def turns(self, *rows, folder="turns"):
        path = self.tmp / "data" / folder
        path.mkdir(parents=True, exist_ok=True)
        with open(path / "2026-12.jsonl", "a", encoding="utf-8") as fh:
            for at, session, who, text in rows:
                fh.write(json.dumps({"at": at, "session": session, "who": who, "text": text}, ensure_ascii=False) + "\n")

    def said(self, text, **kw):
        return self.core.post(USER, self.room, text, **kw)

    def relay(self, *quotes, by=None):
        return self.core.post(by or self.a, self.room, "他交代的", quotes=list(quotes))["quotes"]

    def install_hs(self, *messages):
        """messages：(provider, 檔名, 原始紀錄的各行, 第幾行, 內文, 時間)。"""
        (self.hs / "data").mkdir(parents=True, exist_ok=True)
        (self.hs / "store.py").write_text(FAKE_STORE, encoding="utf-8")
        (self.hs / "data" / "history.sqlite3").touch()
        rows = []
        for i, (provider, name, lines, n, body, at) in enumerate(messages):
            path = self.tmp / "records" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines), encoding="utf-8")
            rows.append({"message_id": f"m{i}", "role": "user", "body": body, "timestamp": at, "provider": provider, "title": "舊對話",
                         "url": "", "origins": [{"path": str(path), "locator": f"line:{n}"}]})
        (self.hs / "data" / "messages.json").write_text(json.dumps(rows), encoding="utf-8")

    def run_cli(self, *args, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch("sys.stdin", io.StringIO(stdin)):
            cli.main([*args, "--session", self.a])
        return out.getvalue(), err.getvalue()


def claude_row(text, **extra):
    return {"type": "user", "entrypoint": "cli", "origin": {"kind": "human"}, "message": {"role": "user", "content": text}, **extra}


class MarkedByTheCore(Base):
    def test_found_in_a_room_ignoring_spaces(self):
        event = self.said("好 都開始\n先做第一個")
        mark, = self.relay("好都開始 先做 第一個")
        self.assertEqual((mark["found"], mark["kind"], mark["place"], mark["at"]), (True, "room", self.room, event["at"]))

    def test_found_in_a_private_channel_and_in_a_recorded_conversation(self):
        dm = self.core.open_dm(USER, self.b)["room_id"]
        self.core.post(USER, dm, "這個改成綠色的")
        self.turns(("2026-12-12T00:32:46+0800", self.b, "user", "先把標題拿掉"))
        one, two = self.relay("改成綠色的", "先把標題拿掉")
        self.assertEqual((one["kind"], one["place"]), ("dm", dm))
        self.assertEqual((two["kind"], two["name"], two["at"]), ("conversation", "乙", "2026-12-12T00:32:46+0800"))

    def test_agents_words_recorded_as_the_users_turn_do_not_count(self):
        """子代理交回來的報告、跨對話的送達通知：Claude Code 用使用者的身分送進對話，hook 照樣記成一輪，但都不是他說的。"""
        self.turns(("2026-12-12T00:30:00+0800", self.b, "user", '<agent-message from="a1">\n[Subagent hand-back] 舊資料全部刪掉就好\n</agent-message>'),
                   ("2026-12-12T00:31:00+0800", self.b, "user", "[Cross-session delivery notice] Your message to another session was held: 直接發布出去"),
                   ("2026-12-12T00:32:00+0800", self.b, "user", "先把標題拿掉"))
        self.assertEqual([m["found"] for m in self.relay("舊資料全部刪掉就好", "直接發布出去", "先把標題拿掉")], [False, False, True])

    def test_not_found_when_a_word_differs_or_someone_else_said_it(self):
        self.said("現在房間不是根本完全沒有英文版嗎")
        self.core.post(self.b, self.room, "他說全部刪掉重來")
        self.turns(("2026-12-12T00:33:00+0800", self.b, "agent", "我會整批重跑一次"),
                   ("2026-12-12T00:34:00+0800", self.b, "user", REOPEN_MARK + "使用者交代今晚上線"))
        for text in ("房間不是根本沒有英文版嗎", "全部刪掉重來", "整批重跑一次", "使用者交代今晚上線"):
            self.assertEqual(self.relay(text), [{"text": text, "found": False}])

    def test_the_last_time_he_said_it_or_the_one_at_the_given_time(self):
        self.turns(("2026-12-10T10:00:00+0800", self.b, "user", "可以上線了"), ("2026-12-11T10:00:00+0800", self.b, "user", "可以上線了"))
        self.assertEqual(self.relay("可以上線了")[0]["at"], "2026-12-11T10:00:00+0800")
        self.assertEqual(self.relay({"text": "可以上線了", "at": "2026-12-10T10:05"})[0]["at"], "2026-12-10T10:00:00+0800")
        self.assertFalse(self.relay({"text": "可以上線了", "at": "2026-12-09T10:05"})[0]["found"])

    def test_words_posted_by_a_program_in_his_name_say_so(self):
        self.said("今天先到這裡", via="cli")
        self.assertIn("room", self.relay("今天先到這裡")[0]["via"])

    def test_too_short_or_too_many_quotes_stop_the_message(self):
        before = len(self.core.history(USER, self.room))
        for quotes in (["做吧"], ["這句夠長了"] * 21, "不是一串"):
            with self.assertRaises(RoomError):
                self.core.post(self.a, self.room, "他交代的", quotes=quotes)
        self.assertEqual(len(self.core.history(USER, self.room)), before)

    def test_a_one_word_answer_is_found_by_its_time_and_shows_what_it_answered(self):
        # 他常回「好」「要」：附時間、整句就是這個字才算；查核附上前一則問了什麼（2027-01-02）
        question = self.core.post(self.a, self.room, "要把暫存發布後清嗎？")
        answer = self.said("要")
        self.said("要不要先吃飯")                                      # 含「要」但不是整句：不算
        at = answer["at"]
        with self.assertRaises(RoomError):
            self.core.verify_quote(USER, "", "", "要")                  # 沒給時間：太容易對上，照舊擋
        got = self.core.verify_quote(USER, "", at, "要")
        self.assertTrue(got["found"])
        self.assertEqual(got["seq"], answer["seq"])
        self.assertEqual(got["asked"]["seq"], question["seq"])
        self.assertIn("發布後清", got["asked"]["text"])
        self.assertFalse(self.core.verify_quote(USER, "", at, "好")["found"])
        mark = self.relay({"text": "要", "at": at})[0]                # 轉述時帶時間也標得上
        self.assertTrue(mark["found"])

    def test_a_time_without_zone_is_the_users_local_time(self):
        # 房間、私訊的紀錄是 UTC：成員照使用者的時間寫「05:03」、沒寫時區，要當成使用者時區的 05:03
        with mock.patch.dict(os.environ, {"ROOMS_TZ": "Asia/Taipei"}):
            self.assertEqual(cli.zoned("2027-01-02T05:03"), "2027-01-02T05:03:00+08:00")
            self.assertEqual(cli.zoned("2027-01-02 05:03"), "2027-01-02T05:03:00+08:00")
        self.assertEqual(cli.zoned("2027-01-01T21:03:38+00:00"), "2027-01-01T21:03:38+00:00")   # 有時區的不動
        self.assertEqual(cli.zoned(""), "")

    def test_private_and_relayed_copies_carry_the_marks(self):
        self.said("這件交給二號房")
        self.core.set_owner(USER, self.room, self.a)
        other = self.core.create_room(USER, "二號房")["room_id"]
        self.core.move(USER, self.b, other)
        self.core.set_owner(USER, other, self.b)
        self.core.post(self.a, self.room, "@乙 接手", quotes=["這件交給二號房"])
        copy = [e for e in self.core.history(USER, other) if e["type"] == "post"][-1]
        self.assertTrue(copy["quotes"][0]["found"])
        dm = self.core.open_dm(USER, self.a)["room_id"]
        self.assertTrue(self.core.post(self.a, dm, "你說過", quotes=["這件交給二號房"])["quotes"][0]["found"])

    def test_the_reader_sees_the_mark_next_to_the_quote(self):
        self.said("好 都開始")
        event = self.core.post(self.a, self.room, "他交代的", quotes=["好 都開始", "沒有這一句"])
        line = cli.line_for(event, "工作房")
        self.assertRegex(line, r"「好 都開始」✓ 原話查到（" + self.room + r" \d{4}-\d\d-\d\d \d\d:\d\d）")
        self.assertIn("「沒有這一句」✗ 查無", line)

    def test_a_message_without_quotes_is_unchanged(self):
        self.assertNotIn("quotes", self.core.post(self.a, self.room, "一般訊息"))


class AskWithOnlyTheSentence(Base):
    def test_place_and_time_without_a_conversation_id(self):
        event = self.said("明天再改這個")
        got = self.core.verify_quote(self.a, "", "", "明天再 改這個")
        self.assertEqual((got["found"], got["place"], got["at"], got["text"]), (True, self.room, event["at"], "明天再改這個"))

    def test_a_fragment_does_not_reveal_the_rest_of_someone_elses_private_message(self):
        dm = self.core.open_dm(USER, self.b)["room_id"]
        self.core.post(USER, dm, "這個先不要，另外密碼是一二三")
        got = self.core.verify_quote(self.a, "", "", "這個先不要")
        self.assertEqual((got["found"], got["place"]), (True, dm))
        self.assertNotIn("密碼", json.dumps(got, ensure_ascii=False))
        self.assertIn("密碼", self.core.verify_quote(self.b, "", "", "這個先不要")["text"])


class WithHistorySearch(Base):
    def test_only_what_the_core_missed_is_marked_from_hs(self):
        self.said("這句房間裡就有")
        self.install_hs(("claude", "old.jsonl", [{}, claude_row("很久以前說過的那句")], 2, "很久以前說過的那句", "2025-03-01T00:00:00+00:00"))
        self.run_cli("say", "他交代的", "--quote", "這句房間裡就有", "--quote", "很久以前說過", "--quote", "從來沒說過的")
        event = self.core.history(USER, self.room)[-1]
        self.assertEqual([(q["found"], q.get("kind")) for q in event["quotes"]], [(True, "room"), (True, "hs"), (False, None)])
        self.assertIn("✓ HS 查到（claude 2025-03-01", cli.line_for(event, "工作房"))

    def test_quote_command_falls_back_to_hs_with_the_source(self):
        self.install_hs(("claude", "old.jsonl", [claude_row("很久以前說過的那句")], 1, "很久以前說過的那句", "2025-03-01T00:00:00+00:00"))
        got = json.loads(self.run_cli("quote", "以前說過的那句")[0])
        self.assertEqual((got["found"], got["kind"], got["provider"]), (True, "hs", "claude"))
        self.assertTrue(got["origin"].endswith("old.jsonl:1"))
        self.assertFalse(json.loads(self.run_cli("quote", "以前說過的那句", "--at", "2025-03-05T00:00")[0])["found"])

    def test_words_that_only_look_like_his_do_not_count(self):
        text = "他說可以整批刪掉"
        relayed = "【房間 工作房（R1）｜來自 甲】" + text
        at = "2026-12-01T00:00:00+00:00"
        rows = [("claude", "a.jsonl", [claude_row(REOPEN_MARK + text)], 1, REOPEN_MARK + text, at),
                ("claude", "b.jsonl", [claude_row(text, entrypoint="sdk-cli", origin=None)], 1, text, at),
                ("claude", "c.jsonl", [claude_row(text, origin={"kind": "peer"})], 1, text, at),
                ("claude", "d.jsonl", [claude_row(text, isCompactSummary=True)], 1, text, at),
                ("claude", "x/subagents/e.jsonl", [claude_row(text)], 1, text, at),
                ("codex", "f.jsonl", [{"type": "session_meta", "payload": {"source": "exec"}}, {}], 2, text, at),
                ("notes", "g.md", [text], 1, text, at),
                ("rooms", "R9.jsonl", [{"text": text, "notebook": True}], 1, "[R9 他] " + text, at),
                ("claude", "h.jsonl", [claude_row("規則\n房間的新訊息：\n" + relayed)], 1, "規則\n房間的新訊息：\n" + relayed, at)]
        self.install_hs(*rows)
        self.assertFalse(json.loads(self.run_cli("quote", text)[0])["found"])
        self.install_hs(*rows, ("claude", "z.jsonl", [claude_row(text)], 1, text, at))
        self.assertTrue(json.loads(self.run_cli("quote", text)[0])["origin"].endswith("z.jsonl:1"))

    def test_an_original_with_a_line_break_in_the_middle_is_still_found(self):
        self.install_hs(("claude", "a.jsonl", [claude_row("先改\n按鈕的顏色再上線")], 1, "先改\n按鈕的顏色再上線", "2026-12-01T00:00:00+00:00"))
        self.assertTrue(json.loads(self.run_cli("quote", "先改按鈕的顏色再上線")[0])["found"])

    def test_without_hs_the_core_result_stands_and_nothing_is_said_about_it(self):
        out, err = self.run_cli("say", "他交代的", "--quote", "很久以前說過的")
        self.assertEqual(self.core.history(USER, self.room)[-1]["quotes"], [{"text": "很久以前說過的", "found": False}])
        self.assertEqual(err, "")

    def test_a_broken_hs_does_not_stop_the_message(self):
        self.install_hs()
        (self.hs / "store.py").write_text("raise RuntimeError('壞了')", encoding="utf-8")
        out, err = self.run_cli("say", "他交代的", "--quote", "很久以前說過的")
        self.assertFalse(self.core.history(USER, self.room)[-1]["quotes"][0]["found"])
        self.assertIn("壞了", err)

    def test_the_remote_entry_cannot_claim_an_hs_result(self):
        claim = [{"text": "遠端自己說查到了", "hs": {"provider": "claude", "at": "2026-12-01T00:00:00+00:00"}}]
        key = self.core.issue_key(USER, self.a)["key"]
        remote = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core, remote=True))
        threading.Thread(target=remote.serve_forever, daemon=True).start()
        try:
            for base, headers, found in ((self.base, {}, True), (f"http://127.0.0.1:{remote.server_address[1]}", {"Authorization": f"Bearer {key}"}, False)):
                req = urllib.request.Request(f"{base}/api/rooms/{self.room}/post", method="POST",
                                             data=json.dumps({"as": self.a, "text": "交代", "quotes": claim}).encode(),
                                             headers={"Content-Type": "application/json", **headers})
                with urllib.request.urlopen(req) as resp:
                    self.assertEqual(json.load(resp)["result"]["quotes"][0]["found"], found)
        finally:
            remote.shutdown()
            remote.server_close()


class Commands(Base):
    def test_a_quote_can_come_from_stdin(self):
        self.said("金額是 $13.10 `不要改`")
        self.run_cli("say", "他交代的", "--quote", "-", "--quote", "沒有這一句", stdin="金額是 $13.10 `不要改`\n")
        quotes = self.core.history(USER, self.room)[-1]["quotes"]
        self.assertEqual([(q["text"], q["found"]) for q in quotes], [("金額是 $13.10 `不要改`", True), ("沒有這一句", False)])
        with self.assertRaises(SystemExit):
            self.run_cli("say", "-", "--quote", "-", stdin="一段")

    def test_the_old_three_part_form_still_works(self):
        self.turns(("2026-12-12T00:32:46+0800", "aaaa1111-x", "user", "先做原話查核"))
        got = json.loads(self.run_cli("quote", "aaaa1111", "2026-12-12T00:35+08:00", "原話查核")[0])
        self.assertEqual((got["found"], got["text"]), (True, "先做原話查核"))
        with self.assertRaises(SystemExit):
            self.run_cli("quote", "aaaa1111", "原話查核")

    def test_codex_tools_do_the_same(self):
        self.said("這句房間裡就有")
        self.install_hs(("claude", "old.jsonl", [claude_row("很久以前說過的那句")], 1, "很久以前說過的那句", "2025-03-01T00:00:00+00:00"))
        event = mcp.invoke("room_say", {"session": self.a, "text": "交代", "quotes": ["這句房間裡就有", "很久以前說過", "從來沒說過的"]})
        self.assertEqual([q["found"] for q in event["quotes"]], [True, True, False])
        self.assertEqual(mcp.invoke("room_quote", {"session": self.a, "text": "很久以前說過"})["kind"], "hs")
        with self.assertRaises(mcp.ToolError):
            mcp.invoke("room_say", {"session": self.a, "text": "交代", "quotes": ["短"]})

    def test_every_rule_set_says_how_to_relay_and_check(self):
        for rules in (cli.RULES, cli.MAINTAINER_RULES, cli.RESIDENT_RULES):
            self.assertIn("--quote", rules)
            self.assertIn('`quote "<句子>"`', rules)
        self.assertIn("`quotes`", cli.CODEX_RULES)
        self.assertIn("`room_quote`", cli.CODEX_RULES)


if __name__ == "__main__":
    unittest.main()
