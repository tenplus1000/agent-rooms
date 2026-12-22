"""主持人暫時在別間：他負責的那間裡叫他的訊息照樣送到（core.pending）。送出後要記在訊息所在的那間，不是他人在的那間。"""
import json
import tempfile
import unittest
from unittest import mock

from rooms import dispatch, slack
from rooms.core import USER
from tests.test_delivery import LiveServer


class OwnerAwayBase(LiveServer):
    """s-cx、s-claude 都負責 self.room 以外的一間：人在 R2（別人的房），負責的 R1 裡有人找他。"""

    def away(self, who):
        other = "s-claude" if who == "s-cx" else "s-cx"
        self.home = self.core.create_room(USER, "他現在在的房")["room_id"]
        self.core.set_owner(USER, self.room, who)
        self.core.move(who, who, self.home)
        self.core.listen(who, wait=0)
        for i in range(8):                                    # 負責的那間訊息比較多：編號比他人在的那間大
            self.core.post(other, self.room, f"背景 {i}")
        self.core.listen(who, wait=0)
        self.asked = self.core.post(other, self.room, f"@{self.core.name_of(who)} 主持的事")["seq"]
        self.core.register("s-new", "codex", "同房的人")
        self.core.move("s-new", "s-new", self.home)
        return self.core.listen(who, wait=0, triggers_only=True, consume=False)

    def after(self, who):
        cursor = self.core.state["agents"][who]["cursor"]
        self.assertEqual(self.core.listen(who, wait=0, triggers_only=True, consume=False)["events"], [], "送過的不該再送")
        self.assertGreaterEqual(cursor[self.room], self.asked)
        self.assertLessEqual(cursor[self.home], len(self.core.events[self.home]), "他人在的那間不能被推過頭")
        late = self.core.post("s-new", self.home, f"@{self.core.name_of(who)} 這間的事")["seq"]
        got = self.core.listen(who, wait=0, triggers_only=True, consume=False)["events"]
        self.assertIn((self.home, late), [(e["room_id"], e["seq"]) for e in got], "他人在的那間之後找他的不能漏")


class CodexTest(OwnerAwayBase):
    def test_delivered_once_and_acked_where_it_was_said(self):
        got = self.away("s-cx")
        sent = []

        def adapter(kind, sock, request):
            if request["method"] == "thread/state":
                return {"threadRuntimeStatus": {"type": "idle"}}, None
            sent.append(request["params"]["input"][0]["text"])
            return {"turn": {"id": "t"}}, None
        with mock.patch.object(dispatch, "locate", return_value=("cli", "/s", "x")), mock.patch.object(dispatch, "adapter", adapter), \
                mock.patch.object(dispatch.time, "sleep"), mock.patch.object(dispatch, "user_active", return_value=0), \
                mock.patch.object(dispatch, "edit_blocked", return_value=False), mock.patch.object(dispatch, "codex_member", return_value={}):
            dispatch.Worker("s-cx").deliver(*dispatch.batch_of(got))
        self.assertIn(f"（{self.room}）｜來自 主持】@工人 主持的事", sent[0])
        self.after("s-cx")


class BackgroundClaudeTest(OwnerAwayBase):
    def turn(self, got, out, code=0):
        proc = mock.Mock(returncode=code, pid=1)
        proc.communicate.return_value = (json.dumps(out), "")
        with tempfile.TemporaryDirectory() as d, mock.patch.object(dispatch, "CLAUDE_MEMBERS", d), \
                mock.patch.object(dispatch, "claude_member", return_value={"home": d, "cwd": d, "mode": "auto", "account": "a", "started": True}), \
                mock.patch.object(dispatch, "prepare_resume"), mock.patch.object(dispatch, "claude_transcript_path", return_value=None), \
                mock.patch.object(dispatch.subprocess, "Popen", return_value=proc) as popen:
            dispatch.HeadlessClaudeWorker("s-claude").turn(*dispatch.batch_of(got))
            self.runs = popen.call_count

    def test_delivered_once_and_acked_where_it_was_said(self):
        self.turn(self.away("s-claude"), {"type": "result", "result": "處理好了"})
        self.after("s-claude")

    def test_quota_puts_it_back_in_the_right_room(self):
        got = self.away("s-claude")
        self.turn(got, {"type": "result", "is_error": True, "result": "You've hit your session limit"}, 1)
        again = self.core.listen("s-claude", wait=0, triggers_only=True, consume=False)
        self.assertEqual([(e["room_id"], e["seq"]) for e in again["events"]], [(e["room_id"], e["seq"]) for e in got["events"]])


if __name__ == "__main__":
    unittest.main()
