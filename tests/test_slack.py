import os
import time
os.environ["ROOMS_JUDGE"] = "off"
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

from rooms import cli, dispatch, slack
from rooms.core import Core, USER
from rooms.server import make_handler


class FakeSlack:
    """假的 Slack：記下發的文，討論串回覆由測試放進去。"""

    def __init__(self):
        self.posts = []          # [(ts, text)]
        self.replies = {}        # ts -> [msg]
        self.fail = None
        self.uploads = []
        self.channel = []        # 頻道裡的頂層訊息（舊到新）
        self.shared = {}

    def __call__(self, method, token, params=None, body=None):
        if method == "chat.postMessage":
            if self.fail:
                raise self.fail
            ts = f"{1000 + len(self.posts)}.000100"
            self.posts.append((ts, body["text"]))
            return {"ok": True, "ts": ts}
        if method == "files.getUploadURLExternal":
            fid = f"F{len(self.uploads)}"
            self.uploads.append({"id": fid, "name": params["filename"]})
            return {"ok": True, "upload_url": "https://up/" + fid, "file_id": fid}
        if method == "files.completeUploadExternal":
            ts = f"{1000 + len(self.posts)}.000100"
            self.posts.append((ts, body["initial_comment"]))
            self.shared = {f["id"]: ts for f in body["files"]}
            return {"ok": True}
        if method == "files.info":
            return {"ok": True, "file": {"shares": {"public": {"C1": [{"ts": self.shared[params["file"]]}]}}}}
        if method == "conversations.history":
            return {"ok": True, "messages": [m for m in reversed(self.channel) if float(m["ts"]) > float(params["oldest"])]}
        if method == "conversations.replies":
            ts = params["ts"]
            return {"ok": True, "messages": [{"ts": ts, "user": "UBOT"}] + self.replies.get(ts, [])}
        raise AssertionError(method)


class SlackMemberTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.core = Core(self._tmp.name)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.fake = FakeSlack()
        self.patches = [mock.patch.object(cli, "BASE", base), mock.patch.object(dispatch, "BASE", base),
                        mock.patch.object(slack, "slack", self.fake),
                        mock.patch.object(slack, "STATE_DIR", os.path.join(self._tmp.name, "slack")),
                        mock.patch.object(slack, "SEND_GAP", 0),
                        mock.patch.dict(os.environ, {"ROOMS_DATA_DIR": self._tmp.name}),
                        mock.patch.object(slack, "put", lambda url, data: self.put.append((url, data))),
                        mock.patch.object(slack, "download", lambda url, token: b"from-slack:" + url.encode())]
        self.put = []
        for p in self.patches:
            p.start()
        self.core.register("s-a", "claude", "甲")
        self.core.register("dots-x", "dots", "小點")
        self.room = self.core.create_room("s-a", "房")["room_id"]
        for sid in ("s-a", "dots-x"):
            self.core.move(sid, sid, self.room)
        self.core.listen("dots-x", wait=0)
        self.worker = slack.SlackWorker("dots-x", {"channel": "C1", "user": "UDOT"}, token="t")

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def pending(self):
        return self.core.listen("dots-x", wait=0, triggers_only=True, consume=False, heartbeat=False)

    def test_members_from_env(self):
        with mock.patch.dict(os.environ, {"ROOMS_SLACK_MEMBERS": "dots-x=C1:UDOT, bad, y=C2:U2"}):
            self.assertEqual(slack.members(), {"dots-x": {"channel": "C1", "user": "UDOT"},
                                               "y": {"channel": "C2", "user": "U2"}})

    def test_each_wake_is_its_own_post_with_context(self):
        self.core.post("s-a", self.room, "隨便聊聊")
        self.core.post("s-a", self.room, "@小點 第一件 <@U999>")
        self.core.post("s-a", self.room, "@小點 第二件")
        got = self.pending()
        self.worker.deliver(got["room_id"], got["events"])
        self.assertEqual(len(self.fake.posts), 2)                    # 不合併
        first, second = self.fake.posts[0][1], self.fake.posts[1][1]
        self.assertIn("前情", first)
        self.assertIn("隨便聊聊", first)
        self.assertIn("&lt;@U999&gt;", first)                         # 房裡寫的不會變成真的 @
        self.assertNotIn("前情", second)
        self.assertTrue(first.startswith("〔找你的，請處理〕"))         # 找它的那則在最前面，前情包起來放後面
        self.assertLess(first.index("第一件"), first.index("〔前情"))
        self.assertIn("〔前情結束〕", first)
        self.assertEqual(len(self.worker.state["sent"]), 2)
        self.assertEqual(self.pending()["events"], [])               # 都推進了
        agent = next(a for a in self.core.overview()["agents"] if a["session"] == "dots-x")
        self.assertEqual(agent["delivery"]["action"], "slack_sent")

    def away(self):
        """它負責 self.room、人在別間：self.room 裡有人找它，它在的那間也有背景對話。"""
        self.home = self.core.create_room(USER, "它現在在的房")["room_id"]
        self.core.set_owner(USER, self.room, "dots-x")
        self.core.move("dots-x", "dots-x", self.home)
        self.core.listen("dots-x", wait=0)
        for i in range(8):                                    # 負責的那間訊息比較多：編號比它人在的那間大
            self.core.post("s-a", self.room, f"背景 {i}")
        self.core.listen("dots-x", wait=0)
        self.core.register("s-new", "codex", "同房的人")
        self.core.move("s-new", "s-new", self.home)
        self.core.post("s-new", self.home, "這間的閒聊")
        self.asked = self.core.post("s-a", self.room, "@小點 主持的事")["seq"]
        got = self.pending()
        self.worker.deliver(got["room_id"], got["events"])

    def test_owner_away_is_delivered_once_and_acked_where_it_was_said(self):
        self.away()
        self.assertEqual(len(self.fake.posts), 1)
        self.assertEqual(self.pending()["events"], [])               # 送過的不再送
        cursor = self.core.state["agents"]["dots-x"]["cursor"]
        self.assertGreaterEqual(cursor[self.room], self.asked)
        self.assertLessEqual(cursor[self.home], len(self.core.events[self.home]))
        self.core.post("s-new", self.home, "@小點 這間的事")           # 它人在的那間之後找它的不能漏
        got = self.pending()
        self.worker.deliver(got["room_id"], got["events"])
        self.assertEqual(len(self.fake.posts), 2)
        self.assertIn("這間的事", self.fake.posts[1][1])
        self.assertIn("這間的閒聊", self.fake.posts[1][1])             # 這間的前情跟著這間的訊息

    def test_owner_away_message_is_labelled_with_its_own_room(self):
        self.away()
        text = self.fake.posts[0][1]
        self.assertIn(f"【房間 房（{self.room}）", text)
        self.assertNotIn("這間的閒聊", text)                          # 別間的對話不當它的前情
        row = next(iter(self.worker.state["sent"].values()))
        self.assertEqual((row["room_id"], row["seq"]), (self.room, self.asked))

    def test_owner_away_no_reply_reminds_the_asker_in_the_right_room(self):
        self.away()
        row = next(iter(self.worker.state["sent"].values()))
        row["at"] -= slack.NO_REPLY + 1
        self.worker.poll()
        last = self.core.events[self.room][-1]
        self.assertEqual((last["type"], last["action"]), ("delivery", "no_reply"))
        self.assertIn("s-a", last["wake"])

    def test_owner_away_reply_goes_back_to_the_room_that_asked(self):
        self.away()
        ts = self.fake.posts[0][0]
        self.fake.replies[ts] = [{"ts": "2000.1", "user": "UDOT", "text": "收到"}]
        self.worker.poll()
        said = {rid: [e["text"] for e in self.core.events[rid] if e["type"] == "post" and e["from"] == "dots-x"]
                for rid in (self.home, self.room)}
        self.assertEqual(said, {self.home: [], self.room: ["收到"]})

    def test_sleeping_member_is_woken_once_per_batch_after_posting(self):
        """同時設了叫醒網址的（平時睡著、不會自己看頻道）：一批發完按一次門鈴，沒設的不按。"""
        fired = []
        self.worker.conf["fire"] = "trig_x"
        self.worker.fire_token = "ft"
        with mock.patch("rooms.fire.fire", lambda trig, tok, text: fired.append((trig, tok, text)) or "cse_1"):
            self.core.post("s-a", self.room, "@小點 第一件")
            self.core.post("s-a", self.room, "@小點 第二件")
            got = self.pending()
            self.worker.deliver(got["room_id"], got["events"])
            self.assertEqual(len(self.fake.posts), 2)
            self.assertEqual(len(fired), 1)                       # 一批一次
            self.assertEqual(fired[0][:2], ("trig_x", "ft"))
            del self.worker.conf["fire"]
            self.core.post("s-a", self.room, "@小點 第三件")
            got = self.pending()
            self.worker.deliver(got["room_id"], got["events"])
            self.assertEqual(len(fired), 1)                       # 沒設網址的照舊只發 Slack

    def test_sleeping_member_is_woken_for_command_results_and_told_the_right_cost(self):
        """靠網址醒來的：頻道新訊息叫不醒它，指令結果發出後也要按門鈴；說明裡不寫頻道觸發額度那句。"""
        fired = []
        self.worker.conf["fire"] = "trig_x"
        self.worker.fire_token = "ft"
        with mock.patch("rooms.fire.fire", lambda trig, tok, text: fired.append(text) or "cse_1"):
            self.reply("/room files")
        self.assertEqual(len(fired), 2)                           # 房裡找它一次、指令結果一次
        for _, body in self.fake.posts:
            self.assertNotIn("每回一則都會用掉你一次觸發", body)
            self.assertIn("回你的那則會再叫醒你一次", body)

    def test_sleeping_member_is_woken_hourly_to_sync_its_users_words(self):
        fired = []
        with mock.patch("rooms.fire.fire", lambda trig, tok, text: fired.append(text) or "cse_1"):
            self.assertIsNone(self.worker.hourly(now=10_000))     # 沒設網址：不叫
            self.worker.conf["fire"] = "trig_x"
            self.worker.fire_token = "ft"
            self.assertEqual(self.worker.hourly(now=10_000), "cse_1")
            self.assertIn("/room said", fired[-1])
            self.assertIsNone(self.worker.hourly(now=10_000 + 1800))   # 一小時內不再叫
            self.core.post("s-a", self.room, "@小點 有事")              # 房裡找它也算叫過，定時從這裡重算
            got = self.pending()
            with mock.patch("time.time", return_value=10_000 + 3000):
                self.worker.deliver(got["room_id"], got["events"])
            self.assertIsNone(self.worker.hourly(now=10_000 + 3700))
            self.assertEqual(self.worker.hourly(now=10_000 + 3000 + 3600), "cse_1")
        self.assertEqual(len(fired), 3)
        lit = [t for t in self.core.threads(USER, self.room) if t.get("kind") == "delivery" and not t.get("closed")]
        self.assertEqual(lit, [])                                   # 定時叫醒成功不亮燈

    def test_channel_woken_member_keeps_the_trigger_note_and_no_url(self):
        with mock.patch("rooms.fire.fire", side_effect=AssertionError("沒設網址不該按")):
            self.reply("/room files")
        self.assertIn("每回一則都會用掉你一次觸發", self.fake.posts[-1][1])

    def test_sleeping_member_wake_failure_is_reported_but_posts_stay(self):
        self.worker.conf["fire"] = "trig_x"
        self.worker.fire_token = "ft"
        with mock.patch("rooms.fire.fire", side_effect=RuntimeError("HTTP 400")):
            self.core.post("s-a", self.room, "@小點 第一件")
            got = self.pending()
            self.worker.deliver(got["room_id"], got["events"])
        self.assertEqual(len(self.fake.posts), 1)
        self.assertEqual(self.pending()["events"], [])
        agent = next(a for a in self.core.overview()["agents"] if a["session"] == "dots-x")
        self.assertIn("叫醒", agent["delivery"]["detail"])

    def test_reply_in_thread_is_posted_back_once(self):
        self.core.post("s-a", self.room, "@小點 幫看一下")
        got = self.pending()
        self.worker.deliver(got["room_id"], got["events"])
        ts = self.fake.posts[0][0]
        self.fake.replies[ts] = [{"ts": "2000.1", "user": "UOTHER", "text": "路人"},
                                 {"ts": "2000.2", "user": "UDOT", "text": "看好了 &lt;3 @甲"}]
        self.worker.poll()
        self.worker.poll()                                            # 第二次不重貼
        posts = [e for e in self.core.history(USER, self.room)
                 if e["type"] == "post" and e["from"] == "dots-x"]
        self.assertEqual([e["text"] for e in posts], ["看好了 <3 @甲"])
        self.assertIn("s-a", posts[0].get("wake", []))                # 回覆裡 @ 人照常叫醒

    def test_own_attachments_go_with_the_post_context_ones_do_not(self):
        import base64
        up = lambda name: self.core.save_file("s-a", self.room, name, base64.b64encode(b"data-" + name.encode()).decode())
        self.core.post("s-a", self.room, "前面貼的", files=[up("old.txt")])
        self.core.post("s-a", self.room, "@小點 看這個", files=[up("new.png")])
        got = self.pending()
        self.worker.deliver(got["room_id"], got["events"])
        self.assertEqual([u["name"] for u in self.fake.uploads], ["new.png"])      # 只傳它自己那則的
        self.assertEqual(self.put[0][1], b"data-new.png")
        ts, text = self.fake.posts[0]
        self.assertIn("new.png（附在這則）", text)
        self.assertIn("old.txt（沒有傳過來", text)
        self.assertIn(ts, self.worker.state["sent"])                               # 回覆照樣追得到

    def test_judged_wake_sends_text_but_not_files(self):
        import base64
        f = self.core.save_file("s-a", self.room, "x.txt", base64.b64encode(b"x").decode())
        self.core.post("s-a", self.room, "幫我看這個", files=[f],
                       judged={"probs": {"小點": 0.9, "甲": 0.1}})                # 沒寫 @，判官判在找它
        got = self.pending()
        self.worker.deliver(got["room_id"], got["events"])
        self.assertEqual(self.fake.uploads, [])
        self.assertEqual(len(self.fake.posts), 1)
        self.assertIn("x.txt（沒有傳過來", self.fake.posts[0][1])

    def test_reply_files_land_in_the_room_folder(self):
        self.core.post("s-a", self.room, "@小點 回個檔")
        got = self.pending()
        self.worker.deliver(got["room_id"], got["events"])
        ts = self.fake.posts[0][0]
        self.fake.replies[ts] = [{"ts": "2000.3", "user": "UDOT", "text": "給你", "files": [
            {"name": "back.txt", "size": 4, "url_private_download": "https://f/back"},
            {"name": "tool.exe", "size": 4, "url_private_download": "https://f/exe"}]}]
        self.worker.poll()
        post = [e for e in self.core.history(USER, self.room) if e["type"] == "post" and e["from"] == "dots-x"][-1]
        self.assertEqual([f["name"] for f in post["files"]], ["back.txt"])
        self.assertIn("tool.exe（類型不收或太大，留在 Slack）", post["text"])
        with open(cli.file_path(post["files"][0]["rel"]), "rb") as fh:
            self.assertEqual(fh.read(), b"from-slack:https://f/back")

    def test_reply_with_nowhere_to_go_is_not_retried_forever(self):
        self.core.post("s-a", self.room, "@小點 在嗎")
        got = self.pending()
        self.worker.deliver(got["room_id"], got["events"])
        self.core.move(USER, "dots-x", None)
        self.core.move(USER, "s-a", None)
        self.core.delete_room(USER, self.room)
        ts = self.fake.posts[0][0]
        self.fake.replies[ts] = [{"ts": "2000.9", "user": "UDOT", "text": "在"}]
        self.worker.poll()
        self.assertEqual(self.worker.state["sent"][ts]["seen"], ["2000.9"])

    def test_own_words_are_not_sent_back(self):
        self.core.post("dots-x", self.room, "請 @小點 重貼")          # 回覆裡提到自己
        got = self.core.listen("dots-x", wait=0, consume=False, heartbeat=False)
        self.worker.deliver(got["room_id"], got["events"])
        self.assertEqual(self.fake.posts, [])

    def test_whiteboard_goes_along_when_it_changed(self):
        self.core.set_whiteboard(USER, self.room, "白板暗號 7")
        for text in ("@小點 一", "@小點 二"):
            self.core.post("s-a", self.room, text)
            got = self.pending()
            self.worker.deliver(got["room_id"], got["events"])
        self.assertIn("白板暗號 7", self.fake.posts[0][1])
        self.assertNotIn("白板暗號 7", self.fake.posts[1][1])         # 沒改就不再附

    def reply(self, text, files=None):
        self.core.post("s-a", self.room, "@小點 做事")
        got = self.pending()
        self.worker.deliver(got["room_id"], got["events"])
        ts = self.fake.posts[-1][0]
        self.fake.replies[ts] = [{"ts": f"3000.{len(self.fake.posts)}", "user": "UDOT", "text": text, "files": files or []}]
        self.worker.poll()

    def test_command_lines_run_and_stay_out_of_the_room(self):
        other = self.core.create_room(USER, "別間")["room_id"]
        self.reply(f"好，我過去\n/room move {other.lower()}")
        posts = [e for e in self.core.history(USER, self.room) if e["type"] == "post" and e["from"] == "dots-x"]
        self.assertEqual([e["text"] for e in posts], ["好，我過去"])
        me = next(a for a in self.core.overview()["agents"] if a["session"] == "dots-x")
        self.assertEqual(me["room_id"], other)

    def test_files_and_get_go_back_to_it(self):
        import base64
        self.core.save_file("s-a", self.room, "報表.csv", base64.b64encode(b"a,b").decode())
        self.reply("/room files")
        listing = self.fake.posts[-1][1]
        self.assertIn("報表.csv｜甲", listing)
        self.assertEqual(len([e for e in self.core.history(USER, self.room) if e.get("from") == "dots-x" and e["type"] == "post"]), 0)
        ts = self.fake.posts[-1][0]
        self.fake.replies[ts] = [{"ts": "3100.1", "user": "UDOT", "text": "/room get 報表.csv"}]
        self.worker.poll()
        self.assertEqual(self.fake.uploads[-1]["name"], "報表.csv")
        self.assertEqual(self.put[-1][1], b"a,b")

    def test_said_stores_its_users_words_for_quote_checks(self):
        """它把使用者在它 App 裡說的話推上來（JSON，換行被壓成空格也能讀），存成它的原話，原話查核查得到。"""
        import json as _json
        rows = [{"text": "開一個成員去查 - 補助的截止日", "said_at": "2026-12-19T21:00:00+08:00", "msg_id": "m1", "who": "user"},
                {"text": "好，我來開", "said_at": "2026-12-19T21:00:05+08:00", "msg_id": "m1", "who": "agent"}]
        self.reply("/room said " + _json.dumps(rows, ensure_ascii=False))
        self.assertFalse(any("/room said 收到" in t for _, t in self.fake.posts))  # 存好不回話（省它的觸發次數）
        saved = [r for f in self.core._turn_files() if "dots-x" in str(f) for r in map(_json.loads, open(f))]
        self.assertEqual([(r["who"], r["text"], r["via"], r["source"]) for r in saved],
                         [("user", rows[0]["text"], "slack", "uploaded"), ("agent", "好，我來開", "slack", "uploaded")])
        posts = [e for e in self.core.history(USER, self.room) if e["type"] == "post" and e["from"] == "dots-x"]
        self.assertEqual(posts, [])                                    # 不貼進房間
        self.reply("/room said " + _json.dumps(rows[0], ensure_ascii=False))   # 同一筆再推：不重存
        self.assertEqual(sum(1 for f in self.core._turn_files() if "dots-x" in str(f) for _ in open(f)), 2)

    def test_vault_snapshot_goes_to_its_own_vault_not_the_room(self):
        self.reply('/room vault MEMORY.md "第一行\\n第二行 - 不是指令"')
        saved = sorted((self.core.data / "vault" / "dots-x" / "MEMORY.md").iterdir())
        self.assertEqual(saved[-1].read_text(encoding="utf-8"), "第一行\n第二行 - 不是指令")
        self.assertEqual([e for e in self.core.history(USER, self.room) if e["type"] == "post" and e["from"] == "dots-x"], [])

    def test_a_long_command_slack_split_into_parts_is_joined_back(self):
        """Slack 把超過約 4000 字的訊息拆成好幾則：接回一則再做指令，長的記憶快照才存得完整。"""
        body = "第一行\\n" + "記" * 9000 + "\\n最後一行"
        whole = f'/room vault MEMORY.md "{body}"'
        cuts = [whole[:4000], whole[4000:8000], whole[8000:]]
        self.worker.watch_channel()
        start = float(self.worker.state["channel_ts"])
        with mock.patch("time.time", return_value=start + 100):
            self.fake.channel += [{"ts": f"{start + 1 + i * 0.01:.6f}", "user": "UDOT", "text": part} for i, part in enumerate(cuts)]
            self.worker.watch_channel()
        saved = sorted((self.core.data / "vault" / "dots-x" / "MEMORY.md").iterdir())
        self.assertEqual(saved[-1].read_text(encoding="utf-8"), "第一行\n" + "記" * 9000 + "\n最後一行")
        self.assertFalse([p for p in self.fake.posts if "不是合法" in p[1]])

    def test_a_long_part_that_just_arrived_waits_for_the_rest(self):
        self.worker.watch_channel()
        start = float(self.worker.state["channel_ts"])
        self.fake.channel += [{"ts": f"{start + 1:.6f}", "user": "UDOT", "text": '/room vault A.md "' + "x" * 4000}]
        with mock.patch("time.time", return_value=start + 2):
            self.worker.watch_channel()
        self.assertEqual(float(self.worker.state["channel_ts"]), start)      # 游標沒動，下一圈再讀
        self.assertFalse(self.fake.posts)

    def test_vault_and_said_take_an_attached_file_as_the_content(self):
        """只寫 /room vault <檔名> 或 /room said、內容附成檔案：附件原樣當內容，不貼進房間。"""
        import json as _json
        rows = [{"text": "第一句\n換行", "said_at": "2026-12-20T08:00:00Z", "msg_id": "m-file-1", "who": "user"}]
        with mock.patch.object(slack, "download", side_effect=lambda url, token: {
                "https://f/mem": "# 記憶\n第二行 \"引號\"".encode(),
                "https://f/said": _json.dumps(rows, ensure_ascii=False).encode()}[url]):
            self.reply("/room vault MEMORY.md", files=[{"name": "MEMORY.md", "size": 10, "url_private_download": "https://f/mem"}])
            self.reply("/room said", files=[{"name": "said.json", "size": 10, "url_private_download": "https://f/said"}])
        saved = sorted((self.core.data / "vault" / "dots-x" / "MEMORY.md").iterdir())
        self.assertEqual(saved[-1].read_text(encoding="utf-8"), '# 記憶\n第二行 "引號"')
        turns = [_json.loads(l) for l in open(next((self.core.data / "turns-remote" / "dots-x").glob("*.jsonl")), encoding="utf-8")]
        self.assertEqual([t["text"] for t in turns if t.get("msg_id") == "m-file-1"], ["第一句\n換行"])
        posts = [e for e in self.core.history(USER, self.room) if e["type"] == "post" and e["from"] == "dots-x"]
        self.assertEqual(posts, [])                                  # 被指令拿走的附件不貼進房間
        self.assertFalse([p for p in self.fake.posts if "沒有存" in p[1] or "沒讀懂" in p[1]])

    def test_vault_with_text_content_keeps_its_own_file_as_a_room_attachment(self):
        with mock.patch.object(slack, "download", return_value=b"x"):
            self.reply('/room vault A.md "內容"', files=[{"name": "圖.png", "size": 1, "url_private_download": "https://f/p"}])
        saved = sorted((self.core.data / "vault" / "dots-x" / "A.md").iterdir())
        self.assertEqual(saved[-1].read_text(encoding="utf-8"), "內容")
        posts = [e for e in self.core.history(USER, self.room) if e["type"] == "post" and e["from"] == "dots-x"]
        self.assertEqual([f["name"] for f in posts[0]["files"]], ["圖.png"])

    def test_vault_from_the_channel_with_an_attached_file(self):
        self.worker.watch_channel()
        start = float(self.worker.state["channel_ts"])
        self.fake.channel += [{"ts": f"{start + 1:.6f}", "user": "UDOT", "text": "/room vault duet-memory.md",
                               "files": [{"name": "duet-memory.md", "size": 5, "url_private_download": "https://f/m"}]}]
        with mock.patch.object(slack, "download", return_value="整份記憶".encode()):
            self.worker.watch_channel()
        saved = sorted((self.core.data / "vault" / "dots-x" / "duet-memory.md").iterdir())
        self.assertEqual(saved[-1].read_text(encoding="utf-8"), "整份記憶")

    def test_host_request_stores_the_quote_first(self):
        """申請主持時附的原話先存進原話紀錄，再用它的身分送申請（判官在測試裡關著，所以申請本身會被擋）。"""
        import json as _json
        target = self.core.create_room(USER, "要顧的房")["room_id"]
        with mock.patch.object(self.worker, "passthrough") as sent:
            self.reply(f'/room host {target} --quote "你去當 {target} 的主持" --said-at 2026-12-19T21:30:00+08:00')
        saved = [r for f in self.core._turn_files() if "dots-x" in str(f) for r in map(_json.loads, open(f))]
        self.assertEqual([(r["who"], r["text"], r["said_at"], r["via"]) for r in saved],
                         [("user", f"你去當 {target} 的主持", "2026-12-19T21:30:00+08:00", "slack")])
        args = sent.call_args[0]
        self.assertEqual(args[1], "host")
        self.assertNotIn("--said-at", args[2])
        self.assertIn("--quote", args[2])

    def test_spawn_without_a_quote_is_refused_and_told_how(self):
        """開成員要附使用者原話：沒附就不申請、不存，告訴它怎麼寫。"""
        import subprocess
        self.core.set_owner(USER, self.room, "dots-x")
        with mock.patch("subprocess.run", side_effect=AssertionError("不該直接跑 room spawn")), \
                mock.patch("rooms.judge.spawn", side_effect=AssertionError("不該申請")):
            self.reply('/room spawn 畫圖 "把 K6 畫成圖" --role "畫圖表"')
        self.assertIn("--quote", self.fake.posts[-1][1])
        self.assertIn("沒有申請", self.fake.posts[-1][1])
        self.assertNotIn("spawn_requests", self.core.state)

    def test_spawn_stores_the_quote_then_asks(self):
        import datetime
        import json as _json
        self.core.set_owner(USER, self.room, "dots-x")
        said_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        with mock.patch("subprocess.run", side_effect=AssertionError("不該直接跑 room spawn")), \
                mock.patch("rooms.judge.spawn", return_value=(0.9, None)):
            self.reply(f'/room spawn 畫圖 --role "畫圖表" --quote "你開個人去把 K6 畫成圖" --said-at {said_at} --account acct-b -'
                       "\n把 K6 的資料抓下來畫成圖")
        saved = [r for f in self.core._turn_files() if "dots-x" in str(f) for r in map(_json.loads, open(f))]
        self.assertEqual([(r["who"], r["text"], r["via"]) for r in saved], [("user", "你開個人去把 K6 畫成圖", "slack")])
        (req,) = self.core.state["spawn_requests"].values()
        self.assertEqual((req["by"], req["name"], req["role"], req["text"], req["account"], req["status"]),
                         ("dots-x", "畫圖", "畫圖表", "把 K6 的資料抓下來畫成圖", "acct-b", "approved"))

    def test_spawn_refused_by_the_core_is_told_back(self):
        import datetime
        self.core.set_owner(USER, self.room, "dots-x")
        said_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        with mock.patch("rooms.judge.spawn", return_value=(0.1, None)):
            self.reply(f'/room spawn 畫圖 "畫圖" --role "畫圖表" --quote "你自己畫就好不用開人" --said-at {said_at}')
        self.assertIn("沒有申請成", self.fake.posts[-1][1])
        self.assertIn("判官", self.fake.posts[-1][1])

    def test_only_messages_asking_it_can_raise_no_reply(self):
        """換主持這類通知、沒 @ 它的，送過去沒回也不提醒；@ 它的發言判官叫不到（測試裡關著）就照舊提醒。"""
        self.core.post("s-a", self.room, "@小點 存好了嗎？")
        asked = [e for e in self.core.history(USER, self.room) if e["type"] == "post"][-1]
        self.assertTrue(self.core.expects_reply("dots-x", self.room, asked["seq"])["expects"])
        self.core.set_owner(USER, self.room, "dots-x")
        note = [e for e in self.core.history(USER, self.room) if e["type"] != "post"][-1]
        self.assertFalse(self.core.expects_reply("dots-x", self.room, note["seq"])["expects"])
        self.core.post("s-a", self.room, "跟大家說一聲，我先下線")
        other = [e for e in self.core.history(USER, self.room) if e["type"] == "post"][-1]
        self.assertFalse(self.core.expects_reply("dots-x", self.room, other["seq"])["expects"])

    def test_said_with_bad_json_is_told_back(self):
        self.reply("/room said 這不是 JSON")
        self.assertIn("要接 JSON", self.fake.posts[-1][1])

    def test_a_relay_name_from_the_network_is_refused(self):
        """遠端連進來的請求不能自稱是轉送程式代送的。"""
        from rooms.core import RoomError
        with self.assertRaises(RoomError):
            self.core.turn_put("dots-x", "冒充", relay="")              # 沒有鑰匙又不是代送：擋

    def test_command_errors_are_told_back(self):
        self.reply("/room move R99")
        self.assertIn("沒做成", self.fake.posts[-1][1])

    def test_it_can_speak_first_from_the_channel(self):
        other = self.core.create_room(USER, "別間")["room_id"]
        self.core.move(USER, "dots-x", None)                      # 不在任何房
        self.worker.watch_channel()                               # 第一次：從現在起算
        start = float(self.worker.state["channel_ts"])
        self.fake.channel += [{"ts": f"{start + 1:.6f}", "user": "UDOT", "text": "還沒進房就講話"}]
        self.worker.watch_channel()
        self.assertIn("不在任何房間", self.fake.posts[-1][1])     # 告訴它先進房
        self.fake.channel += [{"ts": f"{start + 2:.6f}", "user": "UDOT", "text": f"/room move {other}\n@甲 規格好了",
                               "files": [{"name": "spec.md", "size": 3, "url_private_download": "https://f/spec"}]},
                              {"ts": f"{start + 3:.6f}", "user": "UOTHER", "text": "路人"},
                              {"ts": f"{start + 4:.6f}", "user": "UDOT", "text": "回在串裡的", "thread_ts": "1.0"}]
        self.worker.watch_channel()
        me = next(a for a in self.core.overview()["agents"] if a["session"] == "dots-x")
        self.assertEqual(me["room_id"], other)
        posts = [e for e in self.core.history(USER, other) if e["type"] == "post" and e["from"] == "dots-x"]
        self.assertEqual([e["text"] for e in posts], ["@甲 規格好了"])
        self.assertEqual([f["name"] for f in posts[0]["files"]], ["spec.md"])
        self.worker.watch_channel()                               # 同一則不會貼兩次
        self.assertEqual(len([e for e in self.core.history(USER, other) if e["type"] == "post" and e["from"] == "dots-x"]), 1)

    def test_old_threads_are_still_read_slowly(self):
        self.core.post("s-a", self.room, "@小點 在嗎")
        got = self.pending()
        self.worker.deliver(got["room_id"], got["events"])
        ts = self.fake.posts[0][0]
        row = self.worker.state["sent"][ts]
        row["replied"] = row["at"] = row["at"] - slack.WATCH - 10     # 回過、而且超過半小時
        row["polled"] = 0
        self.fake.replies[ts] = [{"ts": "4000.1", "user": "UDOT", "text": "隔很久才回"}]
        self.worker.poll()
        posts = [e["text"] for e in self.core.history(USER, self.room) if e["type"] == "post" and e["from"] == "dots-x"]
        self.assertEqual(posts, ["隔很久才回"])

    def test_long_message_goes_as_a_file(self):
        long = "很長的內容" * 1500 + "結尾暗號"                       # 7500 多字，超過 Slack 不拆不截的長度
        self.core.post("s-a", self.room, "@小點 " + long)
        got = self.pending()
        self.worker.deliver(got["room_id"], got["events"])
        ts, text = self.fake.posts[-1]
        self.assertLess(len(text), slack.LONG)
        self.assertIn("全文在附檔", text)
        self.assertTrue(self.fake.uploads[-1]["name"].endswith(".md"))
        self.assertIn("結尾暗號", self.put[-1][1].decode("utf-8"))
        self.assertIn(ts, self.worker.state["sent"])

    def test_other_room_commands_run_the_room_cli_as_it(self):
        import subprocess
        runs = []
        def fake_run(argv, input=None, **kw):
            runs.append((argv, input))
            return subprocess.CompletedProcess(argv, 0, stdout="成員：甲、小點", stderr="")
        with mock.patch("subprocess.run", side_effect=fake_run):
            self.reply("/room who")
            self.reply("/room task submit T1 --note “做完了”")
            self.reply("/room board --set -\n第一行\n第二行")
            self.reply("/room read --session 別人")
        self.assertEqual(runs[0][0][1:], ["who", "--session", "dots-x"])
        self.assertEqual(runs[1][0][1:], ["task", "submit", "T1", "--note", "做完了", "--session", "dots-x"])
        self.assertEqual(runs[2][1], "第一行\n第二行")
        self.assertEqual(len(runs), 3)                                # 換身分的那個沒跑
        told = [t for _, t in self.fake.posts]
        self.assertTrue(any("成員：甲、小點" in t for t in told))
        self.assertTrue(any("不能加 --session" in t for t in told))
        board_lines = [e["text"] for e in self.core.history(USER, self.room) if e["type"] == "post" and e["from"] == "dots-x"]
        self.assertFalse(any("第一行" in t for t in board_lines))      # 給指令的內容不貼進房間

    def test_dash_content_on_the_same_line(self):
        # 它那邊會把換行壓成空格：- 後面同一行的字就是內容；引號裡的 - 不算
        self.assertEqual(slack.split_commands("/room board --set - 第一行 第二行")[1],
                         [("board", "--set -", "第一行 第二行")])
        self.assertEqual(slack.split_commands('/room task submit T1 --note "a - b"')[1],
                         [("task", 'submit T1 --note "a - b"', None)])
        import subprocess
        with mock.patch("subprocess.run", side_effect=AssertionError("不該跑")):
            self.reply("/room board --set -")                         # 沒內容：不能把白板清空
        self.assertIn("後面沒有內容", self.fake.posts[-1][1])

    def test_thread_reads_stay_under_slacks_limit(self):
        for k in range(60):                                           # 一堆還在等回的串
            self.worker.state["sent"][f"{5000 + k}.1"] = {"room_id": self.room, "seq": k, "from": "s-a", "at": time.time(),
                                                         "replied": None, "seen": [], "warned": True}
        reads = []
        real = self.fake
        def counting(method, token, params=None, body=None):
            if method == "conversations.replies":
                reads.append(params["ts"])
            return real(method, token, params, body)
        with mock.patch.object(slack, "slack", counting):
            self.worker.poll(); self.worker.poll()
        self.assertEqual(len(reads), slack.BUDGET)

    def test_one_message_of_commands_wakes_it_once(self):
        # 每發一則就用掉它一次觸發（每小時約 30 次）：同一則的指令結果合成一則，成功的動作不另外回
        import subprocess
        def fake_run(argv, input=None, **kw):
            failed = argv[1] == "board"
            return subprocess.CompletedProcess(argv, 1 if failed else 0, stdout="輸出：" + argv[1], stderr="")
        before = len(self.fake.posts)
        with mock.patch("subprocess.run", side_effect=fake_run):
            self.reply("/room role 甲 寫角色\n/room who\n/room task claim T1\n/room board --set - 新白板")
        new = self.fake.posts[before + 1:]                            # 第一則是房間找它的那則
        self.assertEqual(len(new), 1)
        self.assertIn("輸出：who", new[0][1])                          # 查詢類要回
        self.assertIn("board", new[0][1])                             # 失敗的要回
        self.assertNotIn("輸出：role", new[0][1])                      # 成功的動作不回
        self.assertNotIn("輸出：task", new[0][1])

    def test_room_refusal_is_told_back_and_not_retried(self):
        """房間明確不收（例如判官擋下）：在 Slack 告訴它原因，這則不再重送；連不上才重試。"""
        from rooms.core import RoomError
        def screen(actor, room_id, text):
            if "擋我" in text:
                raise RoomError("房間沒有收這則：測試的理由", 422)
        self.core.post("s-a", self.room, "@小點 在嗎")
        got = self.pending()
        self.worker.deliver(got["room_id"], got["events"])
        ts = self.fake.posts[0][0]
        self.fake.replies[ts] = [{"ts": "2000.5", "user": "UDOT", "text": "擋我這則"}]
        with mock.patch.object(self.core, "screen_rights", screen):
            self.worker.poll()
            told = [t for _, t in self.fake.posts if "房間沒有收你這則" in t]
            self.assertEqual(len(told), 1)
            self.assertIn("測試的理由", told[0])
            self.assertEqual(self.worker.state["sent"][ts]["seen"], ["2000.5"])     # 算處理完，不再重送
            self.worker.state["sent"][ts]["polled"] = 0
            self.worker.poll()
            self.assertEqual(len([t for _, t in self.fake.posts if "房間沒有收你這則" in t]), 1)
            # 頻道裡主動發的也一樣
            self.worker.watch_channel()
            start = float(self.worker.state["channel_ts"])
            self.fake.channel += [{"ts": f"{start + 1:.6f}", "user": "UDOT", "text": "@甲 擋我第二則"}]
            self.worker.watch_channel()
            self.assertEqual(len([t for _, t in self.fake.posts if "房間沒有收你這則" in t]), 2)
        self.assertFalse([e for e in self.core.history(USER, self.room) if e["type"] == "post" and e["from"] == "dots-x"])

    def test_room_unreachable_is_retried(self):
        self.core.post("s-a", self.room, "@小點 在嗎")
        got = self.pending()
        self.worker.deliver(got["room_id"], got["events"])
        ts = self.fake.posts[0][0]
        self.fake.replies[ts] = [{"ts": "2000.6", "user": "UDOT", "text": "回你"}]
        real = slack.call
        def flaky(method, path, **kw):
            if path.endswith("/post"):
                raise RuntimeError("連不上")
            return real(method, path, **kw)
        with mock.patch.object(slack, "call", flaky):
            self.worker.poll()
        self.assertEqual(self.worker.state["sent"][ts]["seen"], [])                  # 沒貼成：下一輪再試
        self.assertFalse([t for _, t in self.fake.posts if "房間沒有收你這則" in t])

    def test_rejected_post_keeps_message(self):
        self.core.post("s-a", self.room, "@小點 在嗎")
        got = self.pending()
        self.fake.fail = slack.SlackError("not_in_channel")
        with mock.patch.object(slack.time, "sleep"):
            self.worker.deliver(got["room_id"], got["events"])
        self.assertEqual(len(self.pending()["events"]), 1)            # 留著，之後再試
        self.assertEqual(self.core.room(USER, self.room)["lit"], 1)

    def test_no_reply_tells_sender_not_maintainer(self):
        self.core.register("s-m", "claude", "維修")
        self.core.set_global(USER, "s-m", "maintainer")
        self.core.post("s-a", self.room, "@小點 在嗎")
        got = self.pending()
        self.worker.deliver(got["room_id"], got["events"])
        ts = self.fake.posts[0][0]
        self.worker.state["sent"][ts]["at"] -= slack.NO_REPLY + 1
        self.worker.poll()
        self.worker.poll()                                            # 只講一次
        rows = [e for e in self.core.history(USER, self.room) if e["type"] == "delivery"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["action"], "no_reply")
        self.assertEqual(rows[0]["wake"], ["s-a"])
        self.assertIn("沒回應", cli.line_for(rows[0], "房"))

    # ── Slack 把表情送成短碼，進房間前轉回來 ──
    def own_posts(self, room_id):
        return [e["text"] for e in self.core.history(USER, room_id) if e["type"] == "post" and e["from"] == "dots-x"]

    def test_emoji_in_a_thread_reply_reach_the_room_as_unicode(self):
        self.reply("好 :wave: 收到:wave::skin-tone-2: :our_logo:")
        self.assertEqual(self.own_posts(self.room), ["好 👋 收到👋🏻 :our_logo:"])

    def test_emoji_in_a_channel_message_reach_the_room_as_unicode(self):
        self.worker.watch_channel()
        start = float(self.worker.state["channel_ts"])
        self.fake.channel.append({"ts": f"{start + 1:.6f}", "user": "UDOT", "text": "我先開口 :+1:"})
        self.worker.watch_channel()
        self.assertEqual(self.own_posts(self.room), ["我先開口 👍"])

    def test_emoji_in_a_private_answer_reach_the_chat_as_unicode(self):
        dm = self.core.open_dm(USER, "dots-x")["room_id"]
        self.core.post(USER, dm, "在嗎")
        got = self.pending()
        self.worker.deliver(got["room_id"], got["events"])
        self.fake.replies[self.fake.posts[-1][0]] = [{"ts": "3000.1", "user": "UDOT", "text": ":wave:"}]
        self.worker.poll()
        self.assertEqual(self.own_posts(dm), ["👋"])

    def test_emoji_in_what_a_command_writes_are_unicode_too(self):
        import subprocess
        inputs = []
        def fake_run(argv, input=None, **kw):
            inputs.append(input)
            return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")
        with mock.patch("subprocess.run", side_effect=fake_run):
            self.reply("/room board --set -\n進度 :white_check_mark:\n`:wave:`")
        self.assertEqual(inputs, ["進度 ✅\n`:wave:`"])


class SlackEmojiTest(unittest.TestCase):
    def check(self, cases):
        for raw, want in cases:
            with self.subTest(raw=raw):
                self.assertEqual(slack.incoming(raw), want)

    def test_short_codes_and_skin_tones(self):
        self.check([(":wave:", "👋"), ("嗨:wave:你好", "嗨👋你好"), (":wave::wave:", "👋👋"), (":100::1234:", "💯🔢"),
                    (":wave::skin-tone-2:", "👋🏻"), (":wave::skin-tone-6:", "👋🏿"),
                    (":handshake::skin-tone-2::skin-tone-4:", "\U0001faf1\U0001f3fb\u200d\U0001faf2\U0001f3fd"),
                    (":rocket::skin-tone-2:", "🚀🏻"),                  # 沒有膚色的表情：後面照樣是色塊
                    (":skin-tone-3:", "🏼"), ("&lt;:wave:&gt; &amp;", "<👋> &")])

    def test_custom_emoji_stay(self):
        self.check([(":our_logo:", ":our_logo:"), (":our_logo::wave:", ":our_logo:👋"),
                    (":our_logo::skin-tone-2:", ":our_logo::skin-tone-2:"), (":our_logo:wave:", ":our_logo:wave:")])

    def test_code_stays(self):
        self.check([("`:wave:` :wave:", "`:wave:` 👋"),
                    ("前 :wave:\n```\nx = ':wave:'\n:smile:\n```\n後 :wave:",
                     "前 👋\n```\nx = ':wave:'\n:smile:\n```\n後 👋"),
                    ("``` 沒收尾 :wave:", "``` 沒收尾 👋")])

    def test_times_urls_and_addresses_stay(self):
        self.check([("12:30:45", "12:30:45"), ("12:30:wave:", "12:30👋"), ("12:30:100:", "12:30💯"),
                    ("<http://x.test/a:wave:b>", "<http://x.test/a:wave:b>"),
                    ("<https://x.test/:smile:|看 :wave:>", "<https://x.test/:smile:|看 👋>"),
                    ("http://x.test/a:wave:b，:wave:", "http://x.test/a:wave:b，👋"),
                    ("2001:db8:ab:cd::1", "2001:db8:ab:cd::1"), ("00:11:ab:cd:ef:00", "00:11:ab:cd:ef:00"),
                    ("fe80::ab:1", "fe80::ab:1")])


if __name__ == "__main__":
    unittest.main()
