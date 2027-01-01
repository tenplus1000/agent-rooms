"""使用者的訊息記從哪送的：頁面自報手機或電腦，直接打在視窗的由 hook 記；成員收到的文字前面帶標記，舊訊息沒有也照常。"""
import contextlib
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

from rooms import cli, dispatch
from rooms.core import Core
from rooms.identity import REOPEN_MARK, USER, USER_NAME
from rooms.server import make_handler

PHONE, DESKTOP, WINDOW = (f"〔{USER_NAME} 從{x}〕" for x in ("手機", "電腦", "電腦視窗"))


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.core = Core(str(self.tmp / "data"))
        self.a, self.b = "s-a-00001", "s-b-00001"
        for sid, name in ((self.a, "甲"), (self.b, "乙")):
            self.core.register(sid, "claude", name)
        self.room = self.core.create_room(USER, "工作房", self.a)["room_id"]
        self.core.move(USER, self.a, self.room)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core))
        server.daemon_threads = False   # hook 逾時斷線後請求仍可能在存檔，讓 server_close 等它寫完再刪暫存資料
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def web(self, path, actor=USER, sent_from=None, **body):
        """跟頁面一樣送：同源標頭，加上頁面自報的來源。"""
        headers = {"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"}
        if sent_from is not None:
            headers["X-Rooms-Sent-From"] = sent_from
        req = urllib.request.Request(self.base + path, data=json.dumps({"as": actor, **body}).encode(), method="POST", headers=headers)
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read())["result"]

    def last(self, room_id):
        return self.core.history(USER, room_id)[-1]


class PageTest(Base):
    def test_room_message_remembers_phone_or_desktop(self):
        for given, mark in (("phone", PHONE), ("desktop", DESKTOP)):
            self.web(f"/api/rooms/{self.room}/post", sent_from=given, text="看一下")
            event = self.last(self.room)
            self.assertEqual(event["sent_from"], given)
            self.assertIn(mark + "看一下", cli.line_for(event, "工作房", self.a))
            self.assertEqual(event["from_name"], USER_NAME)           # 發言者的名字不變，判官、查核照舊

    def test_private_chat(self):
        dm = self.core.open_dm(USER, self.b)["room_id"]
        self.web(f"/api/rooms/{dm}/post", sent_from="phone", text="在嗎")
        event = self.last(dm)
        self.assertEqual(event["sent_from"], "phone")
        self.assertTrue(cli.line_for(event, "").endswith(PHONE + "在嗎"))

    def test_copy_sent_to_another_rooms_host_keeps_it(self):
        other = self.core.create_room(USER, "別間", self.b)["room_id"]
        with mock.patch.dict(os.environ, ROOMS_JUDGE="off"):  # 直接跑 unittest 也不啟動背景判官
            self.web(f"/api/rooms/{self.room}/post", sent_from="phone", text="@乙 來一下")
        event = self.last(self.room)                     # 2027-01-02 起留在這間、請別房主持來看
        self.assertEqual(event["sent_from"], "phone")
        self.assertIn(self.b, event["wake"])

    def test_board_and_notebook(self):
        card = self.core.plan_add(USER, "做按鈕", [self.room])
        self.web("/api/plan/start", sent_from="phone", id=card["id"], room=self.room)
        self.assertEqual(self.last(self.room)["sent_from"], "phone")
        self.core.set_global(USER, self.b, "maintainer")
        self.core.set_plan_keeper(USER, "maintainer")
        self.web("/api/plan/notebook", sent_from="desktop", text="想到一件事")
        self.core._notebook_wait.cancel()
        self.core._notebook_settle(now=9e12)
        desk = next(r["room_id"] for r in self.core.state["rooms"].values() if r.get("desk") == self.b)
        self.assertEqual(self.last(desk)["sent_from"], "desktop")

    def test_unknown_missing_or_not_the_user_is_not_recorded(self):
        for actor, given in ((USER, None), (USER, "fridge"), (self.a, "phone")):
            self.web(f"/api/rooms/{self.room}/post", actor=actor, sent_from=given, text="哈囉")
            event = self.last(self.room)
            self.assertNotIn("sent_from", event)
            self.assertTrue(cli.line_for(event, "工作房", self.a).endswith("】哈囉"))

    def test_read_and_background_member_show_it(self):
        self.web(f"/api/rooms/{self.room}/post", sent_from="phone", text="看一下")
        out = io.StringIO()
        with mock.patch.object(cli, "BASE", self.base), contextlib.redirect_stdout(out):
            cli.main(["read", "--session", self.a, "--room", self.room])
        self.assertIn(PHONE + "看一下", out.getvalue())
        self.assertIn(PHONE + "看一下", dispatch.render_dm([self.last(self.room)]))


class WindowTest(Base):
    """直接打在 Claude／Codex 視窗的字：hook 看得到，標「電腦視窗」。"""

    def run_hook(self, prompt, session=None, bridge="", env=None):
        home = self.tmp / "claude"
        (home / "sessions").mkdir(parents=True, exist_ok=True)
        (home / "sessions" / "4242.json").write_text(json.dumps(
            {"sessionId": session or self.a, "status": "busy", **({"bridgeSessionId": bridge} if bridge else {})}))
        payload = {"session_id": session or self.a, "hook_event_name": "UserPromptSubmit", "prompt": prompt}
        clean = {k: v for k, v in os.environ.items() if k not in ("ROOMS_DISPATCHED", "CLAUDE_CODE_ENTRYPOINT")}
        clean.update(CLAUDE_CONFIG_DIR=str(home), ROOMS_DATA_DIR=str(self.tmp / "local"), ROOMS_RECORD_TURNS="1", **(env or {}))
        out = io.StringIO()
        with mock.patch.dict(os.environ, clean, clear=True), mock.patch.object(cli, "BASE", self.base), \
                mock.patch.object(cli, "_in_background", lambda *jobs: [job() for job in jobs]), \
                mock.patch.object(cli, "claude_parent", lambda: (4242, "1")), \
                mock.patch("sys.stdin", io.StringIO(json.dumps(payload))), contextlib.redirect_stdout(out):
            cli.hook()
        text = json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"] if out.getvalue() else ""
        files = list((self.tmp / "local" / "turns").glob("*.jsonl"))
        rows = [json.loads(line) for f in files for line in f.read_text(encoding="utf-8").splitlines()]
        return text, rows

    def test_member_sees_it_first_and_the_record_keeps_it(self):
        text, rows = self.run_hook("改成藍色")
        self.assertTrue(text.startswith(WINDOW + "\n"), text[:80])
        self.assertEqual(rows[-1]["sent_from"], "window")

    def test_global_role_sees_it(self):
        self.core.set_global(USER, self.b, "maintainer")
        text, _ = self.run_hook("改成藍色", session=self.b)
        self.assertTrue(text.startswith(WINDOW + "\n"), text[:80])

    def test_remote_control_says_it_cannot_tell(self):
        text, _ = self.run_hook("改成藍色", bridge="session_x")
        first = text.split("\n")[0]
        self.assertIn("用手機遙控這個視窗", first)
        self.assertNotIn(WINDOW, text.split("\n\n")[0])

    def test_turns_the_user_did_not_type_are_not_marked(self):
        for prompt, env in ((REOPEN_MARK + "有新訊息", {}), ("<task-notification>做完了</task-notification>", {}),
                            ('<cross-session-message from="x">做吧</cross-session-message>', {}), ("做吧", {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"})):
            text, rows = self.run_hook(prompt, env=env)
            self.assertFalse(text.startswith("〔"), prompt)
            self.assertFalse([r for r in rows if "sent_from" in r], prompt)

    def test_other_agents_words_are_not_marked_as_the_users(self):
        for prompt in ('<agent-message from="a1"> [Subagent hand-back] 做完了', "[Cross-session delivery notice] Your message was held"):
            text, rows = self.run_hook(prompt)
            self.assertFalse(text.startswith("〔"), prompt)

    def test_rules_tell_members_what_to_do(self):
        for rules in (cli.RULES, cli.CODEX_RULES, cli.MAINTAINER_RULES, cli.RESIDENT_RULES):
            self.assertIn("〔{user} 從手機〕", rules)


if __name__ == "__main__":
    unittest.main()
