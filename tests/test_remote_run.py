"""叫醒程式（rooms/remote_member.py）：成員住在別台機器，同時接兩套核心。用真的核心入口、真的子程序，claude 是假的。"""
import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from rooms import cli, dispatch, remote, server
from rooms.core import USER, Core
from tests.test_sigauth import ssh_line

ROOT = Path(__file__).resolve().parent.parent
ME = "helper"
# 假的 claude：記下參數和收到的內容；PLAN 檔決定這一輪做什麼（shell 指令，環境照這一輪的）
FAKE = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time
text = json.loads(sys.stdin.readline())["message"]["content"]
here = os.path.dirname(os.path.abspath(__file__))
convo = sys.argv[sys.argv.index("--resume" if "--resume" in sys.argv else "--session-id") + 1]
d = os.path.join(os.environ["HOME"], ".claude", "projects", "-w"); os.makedirs(d, exist_ok=True)
open(os.path.join(d, convo + ".jsonl"), "a").close()
with open(os.path.join(here, "calls.jsonl"), "a") as fh:
    fh.write(json.dumps({"args": sys.argv[1:], "text": text, "core": os.environ["ROOMS_CORE"], "at": time.time(),
                         "token": os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"), "extra": os.environ.get("EXTRA")}) + "\n")
plan = os.path.join(here, "plan-" + os.environ["ROOMS_CORE"])
out = ""
if os.path.exists(plan):
    out = subprocess.run(["sh", plan], capture_output=True, text=True).stdout.strip()
with open(os.path.join(here, "calls.jsonl"), "a") as fh:
    fh.write(json.dumps({"end": time.time(), "core": os.environ["ROOMS_CORE"], "out": out}) + "\n")
limit = os.path.join(here, "limit")
hit = os.path.exists(limit)
if hit: os.remove(limit)
print(json.dumps({"type": "system", "subtype": "init", "model": "m"}))
print(json.dumps({"type": "result", "is_error": hit, "duration_ms": 1,
                  "result": "You've hit your session limit · resets 4:50am (Europe/Berlin)" if hit else "最後的回答"}))
sys.exit(1 if hit else 0)
'''


def wait_for(check, seconds=15):
    until = time.time() + seconds
    while time.time() < until:
        if got := check():
            return got
        time.sleep(0.1)
    raise AssertionError("等不到")


class Live:
    """一套測試核心：只開遠端入口。"""
    def __init__(self, folder, pub):
        self.core = Core(folder)
        self.core.register(ME, "", "幫手")
        self.core.add_pubkey(USER, ME, pub)
        self.room = self.core.create_room(USER, "工作", None)["room_id"]
        self.core.move(USER, ME, self.room)
        self.port = 0
        self.up()

    def up(self):
        self.server = server.Server(("127.0.0.1", self.port), server.make_handler(self.core, remote=True))
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def down(self):
        self.server.shutdown()
        self.server.server_close()

    def ask(self, text, room=None):
        return self.core.post(USER, room or self.room, text)

    def dm(self, text):
        return self.ask(text, self.core.open_dm(USER, ME)["room_id"])

    def said(self, room=None):
        return [e["text"] for e in self.core.history(USER, room or self.room) if e["type"] == "post" and e["from"] == ME]


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.key = self.tmp / "id"
        priv = Ed25519PrivateKey.generate()
        self.key.write_bytes(priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, serialization.NoEncryption()))
        self.key.chmod(0o600)
        server.NONCES.seen.clear()
        self.pub = ssh_line(priv)

    def conf(self, **cores):
        for name in ("work", "home", "state"):
            (self.tmp / name).mkdir(exist_ok=True)
        fake = self.tmp / "claude"
        fake.write_text(FAKE)
        fake.chmod(0o755)
        (self.tmp / "token").write_text("假的token\n")
        path = self.tmp / "member.json"
        path.write_text(json.dumps({
            "identity": ME, "cwd": str(self.tmp / "work"), "state": str(self.tmp / "state"), "claude": str(fake), "model": "sonnet", "wait": 1,
            "token_file": str(self.tmp / "token"), "env": {"EXTRA": "x"}, "allow": ["Bash(/opt/tool:*)"],
            "cores": {n: {"url": f"http://127.0.0.1:{c.port}", "key_file": str(self.key)} for n, c in cores.items()}}))
        return path

    def env(self):
        return {**{k: v for k, v in os.environ.items() if not k.startswith("ROOMS_")}, "HOME": str(self.tmp / "home"), "ROOMS_LANG": "zh",
                "ROOMS_JUDGE": "off", "PYTHONPATH": str(ROOT)}


class TwoCores(Base):
    def setUp(self):
        super().setUp()
        self.lap, self.cloud = Live(self.tmp / "a", self.pub), Live(self.tmp / "b", self.pub)
        for live in (self.lap, self.cloud):
            self.addCleanup(live.down)
        self.path = self.conf(筆電=self.lap, 雲端=self.cloud)

    def start(self):
        self.log = open(self.tmp / "log", "a+")
        self.addCleanup(self.log.close)
        proc = subprocess.Popen([sys.executable, "-P", "-m", "rooms.remote_member", str(self.path)], env=self.env(), stdout=self.log, stderr=self.log)

        def stop():
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            time.sleep(0.2)
            if os.environ.get("SHOW_LOG"):
                print((self.tmp / "log").read_text()[-3000:], file=sys.stderr)
        self.addCleanup(stop)
        return proc

    def plan(self, core, script):
        (self.tmp / f"plan-{core}").write_text(script)

    def calls(self, key="text"):
        try:
            rows = [json.loads(x) for x in (self.tmp / "calls.jsonl").read_text().splitlines()]
        except FileNotFoundError:
            return []
        return [r for r in rows if key in r]

    def test_each_core_wakes_it_and_gets_its_own_answer(self):
        for name in ("筆電", "雲端"):
            self.plan(name, f"{ROOT}/bin/room say '我在{name}' --session 別的id > /dev/null")
        self.start()
        self.lap.ask("@幫手 甲事")
        wait_for(lambda: self.lap.said())
        self.cloud.ask("@幫手 乙事")
        wait_for(lambda: self.cloud.said())
        self.assertEqual((self.lap.said(), self.cloud.said()), (["我在筆電"], ["我在雲端"]))
        first, second = self.calls()
        self.assertTrue(first["text"].startswith("【房間叫醒】"))
        self.assertIn("甲事", first["text"])
        self.assertIn("這一輪是「筆電」那套", first["text"])
        self.assertIn("--session-id", first["args"])
        convo = first["args"][first["args"].index("--session-id") + 1]
        self.assertEqual(second["args"][second["args"].index("--resume") + 1], convo)      # 兩套接的是同一個對話
        for part in ("--strict-mcp-config", "sonnet", "Bash(/opt/tool:*)"):
            self.assertIn(part, first["args"])
        self.assertEqual((first["token"], first["extra"]), ("假的token", "x"))

    def test_only_one_turn_at_a_time(self):
        for name in ("筆電", "雲端"):
            self.plan(name, "sleep 1.5")
        self.start()
        self.lap.ask("@幫手 甲")
        self.cloud.ask("@幫手 乙")
        wait_for(lambda: len(self.calls("end")) == 2)
        (_, a), (b, _) = sorted((s["at"], e["end"]) for s in self.calls() for e in self.calls("end") if s["core"] == e["core"])
        self.assertLessEqual(a, b)

    def test_private_message_answer_goes_back_to_the_chat_once(self):
        self.start()
        room = self.cloud.dm("私下問你")["room_id"]
        wait_for(lambda: self.cloud.said(room))
        self.assertEqual(self.cloud.said(room), ["最後的回答"])
        self.assertEqual(self.cloud.said(), [])
        text = self.calls()[0]["text"]
        self.assertTrue(text.startswith("【房間叫醒】【使用者私訊｜"), text[:80])
        self.assertNotIn("POST /api/rooms", text)                       # 遠端入口教人自己打 API 的那段拿掉了
        self.assertEqual(text.count("【使用者私訊｜"), 1)
        self.assertFalse(self.cloud.core.state["rooms"][room].get("dm_wait"))

    def test_private_message_in_the_middle_of_a_turn_is_answered(self):
        hook = json.dumps({"session_id": "x", "hook_event_name": "PostToolUse", "tool_name": "Read"})
        self.plan("雲端", f"while [ ! -f {self.tmp}/go ]; do sleep 0.1; done; echo '{hook}' | {ROOT}/bin/room hook")
        self.start()
        self.cloud.ask("@幫手 慢慢做")
        wait_for(self.calls)
        room = self.cloud.dm("插一句")["room_id"]
        (self.tmp / "go").touch()
        wait_for(lambda: self.cloud.said(room))
        shown = json.loads(self.calls("end")[0]["out"])["hookSpecificOutput"]["additionalContext"]
        self.assertIn("插一句", shown)
        self.assertNotIn("POST /api/rooms", shown)
        time.sleep(1)
        self.assertEqual(len(self.calls()), 1)                          # 插話看過的不會再叫一輪
        self.assertEqual(self.cloud.said(room), ["最後的回答"])

    def test_one_core_down_does_not_stop_the_other_and_it_catches_up(self):
        self.lap.down()
        self.start()
        self.cloud.ask("@幫手 筆電關著")
        wait_for(lambda: self.calls("end"))
        self.lap.up()
        self.lap.ask("@幫手 開機了")
        wait_for(lambda: len(self.calls("end")) == 2, 40)
        self.assertEqual([c["core"] for c in self.calls()], ["雲端", "筆電"])

    def test_answer_is_kept_when_the_core_goes_away_during_the_turn(self):
        self.plan("筆電", f"while [ ! -f {self.tmp}/go ]; do sleep 0.1; done")
        self.start()
        room = self.lap.dm("你好")["room_id"]
        wait_for(self.calls)
        self.lap.down()
        (self.tmp / "go").touch()
        wait_for(lambda: (self.tmp / "state" / "answers-筆電.json").exists(), 60)
        self.lap.up()
        wait_for(lambda: self.lap.said(room), 60)
        self.assertEqual(self.lap.said(room), ["最後的回答"])
        self.assertEqual(len(self.calls()), 1)                          # 不重跑，只補送

    def test_stopping_lets_the_running_turn_finish_and_answer(self):
        self.plan("雲端", "sleep 2")
        proc = self.start()
        room = self.cloud.dm("你好")["room_id"]
        wait_for(self.calls)
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(60), 0)
        self.assertEqual(self.cloud.said(room), ["最後的回答"])

    def test_batch_cut_by_a_reboot_runs_again_and_says_so(self):
        (self.tmp / "state").mkdir(exist_ok=True)
        self.cloud.ask("@幫手 做到一半")
        events = self.cloud.core.listen(ME, 0, triggers_only=True)["events"]          # 上一次已經收下
        (self.tmp / "state" / "batch-雲端.json").write_text(json.dumps({"room_id": self.cloud.room, "events": events, "cuts": 1}))
        self.start()
        wait_for(lambda: self.calls("end"))
        self.assertIn("上次處理到一半被中斷", self.calls()[0]["text"])
        wait_for(lambda: not (self.tmp / "state" / "batch-雲端.json").exists())

    def test_quota_keeps_the_batch(self):
        (self.tmp / "limit").touch()
        self.start()
        self.cloud.ask("@幫手 撞額度")
        wait_for(lambda: self.calls("end"))
        kept = wait_for(lambda: (k := json.loads((self.tmp / "state" / "batch-雲端.json").read_text()))["cuts"] == 0 and k)     # 不算被中斷
        self.assertIn("撞額度", kept["events"][-1]["text"])

    def test_resident_gets_its_rules_and_the_other_side(self):
        for live in (self.lap, self.cloud):
            live.core.set_global(USER, ME, "resident", "管家")
        self.start()
        self.cloud.ask("@管家 看一下")
        call = wait_for(self.calls)[0]
        self.assertIn("常駐代理", call["text"])
        self.assertIn("看一下", call["text"])
        self.assertIn("「筆電」那套的各房間現況", call["text"])
        args = call["args"]
        self.assertIn("Write", args[args.index("--disallowedTools") + 1])
        self.assertFalse(json.loads((self.tmp / "state/data/雲端/perms.json").read_text())["perms"]["edit"])


class Client(Base):
    """room 指令和 hook 自己的那一半。"""
    def setUp(self):
        super().setUp()
        self.live = Live(self.tmp / "a", self.pub)
        self.addCleanup(self.live.down)
        url = f"http://127.0.0.1:{self.live.port}"
        self.path = self.conf(甲=self.live)
        for p in (mock.patch.dict(os.environ, {"ROOMS_URL": url, "ROOMS_KEY_FILE": str(self.key), "ROOMS_IDENTITY": ME,
                                               "ROOMS_DATA_DIR": str(self.tmp / "data"), "ROOMS_CORES": str(self.path)}),
                  mock.patch.object(cli, "BASE", url)):
            p.start()
            self.addCleanup(p.stop)

    def room(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(list(args))
        return out.getvalue()

    def hook(self, tool, given):
        out = io.StringIO()
        payload = {"session_id": "conversation-id", "hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": given}
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), contextlib.redirect_stdout(out):
            cli.hook()
        return out.getvalue()

    def test_key_file_others_can_read_is_refused(self):
        self.key.chmod(0o644)
        remote._secret.cache_clear()
        with self.assertRaises(PermissionError):
            cli.call("GET", "/api/rooms")

    def test_bearer_key_and_no_key(self):
        token = self.tmp / "bearer"
        token.write_text(self.live.core.issue_key(USER, ME)["key"] + "\n")
        token.chmod(0o600)
        with mock.patch.dict(os.environ, ROOMS_KEY_FILE=str(token)):
            self.assertEqual([r["room_id"] for r in cli.call("GET", "/api/rooms")], [self.live.room])
        with mock.patch.dict(os.environ, ROOMS_KEY_FILE=""):
            req = urllib.request.Request("http://127.0.0.1/x")
            remote.sign(req)
            self.assertEqual((req.headers, req.unredirected_hdrs), ({}, {}))      # 連本機核心：跟以前一樣

    def test_core_option_picks_the_core(self):
        with mock.patch.object(cli, "BASE", "http://127.0.0.1:1"):
            self.assertIn("工作", self.room("rooms", "--session", "x", "--core", "甲"))
            with self.assertRaises(SystemExit) as got:
                self.room("rooms", "--session", "x", "--core", "丙")
        self.assertIn("丙", str(got.exception.code))
        self.live.down()
        self.addCleanup(self.live.up)               # 收尾會再關一次
        with self.assertRaises(cli.CoreDown):
            self.room("rooms", "--session", "x", "--core", "甲")

    def test_attachments_both_ways_and_split_upload(self):
        rel = self.live.core.save_file(USER, self.live.room, "圖.txt", "5pqX6Jmf")      # 「暗號」
        self.live.core.post(USER, self.live.room, "看附件", files=[rel])
        out = self.room("read", "--session", "x")
        path = self.tmp / "data" / "files" / rel["rel"]
        self.assertIn(str(path), out)
        self.assertEqual(path.read_text(), "暗號")
        big = self.tmp / "大.txt"
        big.write_bytes(os.urandom(25))
        with mock.patch.object(remote, "PART", 10):
            self.room("say", "交件", "--file", str(big), "--session", "x")
        sent = self.live.core.history(USER, self.live.room)[-1]["files"][0]
        self.assertEqual((Path(self.live.core.data) / "files" / sent["rel"]).read_bytes(), big.read_bytes())

    def test_attachment_path_cannot_leave_the_folder(self):
        opened = []
        remote.fetch([{"files": [{"rel": "../../outside"}, {"rel": "R1/ok"}]}], lambda rel, path: opened.append(rel))
        self.assertEqual(opened, ["R1/ok"])

    def test_role_limits_hold_over_the_network_and_when_it_drops(self):
        write, touch = ("Write", {"file_path": "/tmp/x"}), ("Bash", {"command": "touch /tmp/x"})
        self.assertEqual(self.hook(*write), "")                         # 一般成員不受限
        self.live.core.set_global(USER, ME, "resident", "管家")
        self.live.core.set_role_perms(USER, "resident", {"commands": ["/opt/tool"]})
        for case in (write, touch):
            self.assertIn('"deny"', self.hook(*case))
        self.assertEqual(self.hook("Bash", {"command": "/opt/tool beat"}), "")
        with mock.patch.object(cli, "BASE", "http://127.0.0.1:1"):      # 斷線：照上次問到的
            self.assertIn('"deny"', self.hook(*touch))
            self.assertEqual(self.hook("Bash", {"command": "/opt/tool beat"}), "")
            (self.tmp / "data" / "perms.json").unlink()                 # 從來沒問到過：當成不能改
            self.assertIn('"deny"', self.hook(*touch))

    def test_spawn_needs_the_users_words(self):
        with mock.patch.object(dispatch, "spawn_claude", side_effect=AssertionError("不該在這台開")):
            with self.assertRaises(SystemExit) as got:
                self.room("spawn", "工人", "開工", "--role", "r", "--session", "x")
        self.assertIn("--quote", str(got.exception.code))


class LocalDispatcher(unittest.TestCase):
    def test_it_leaves_members_on_other_machines_alone(self):
        rows = [{"session": s, "kind": "claude", "room_id": "R1", "dm": None, "off": None, "dm_reach": r} for s, r in (("here", "window"), ("away", "self"))]
        self.assertEqual(dispatch.targets(rows, {})[0], {"here": "claude"})


if __name__ == "__main__":
    unittest.main()
