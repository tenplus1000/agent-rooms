"""電腦和手機互傳一段文字：機密不落地、10 分鐘過期、只有使用者鑰匙拿得到、誰能傳、寫進各系統的剪貼簿。"""
import contextlib
import http.client
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from tests.platforms import covers, simulate

from rooms import cli, clipboard, handoff, sigauth
from rooms.core import USER, Core, RoomError
from rooms.server import make_handler

ROOT = Path(__file__).resolve().parent.parent
SECRET = "k3y-楓葉-9f27c1"


def free_ports(n):
    import socket
    socks = [socket.socket() for _ in range(n)]
    try:
        for s in socks:
            s.bind(("127.0.0.1", 0))
        return [s.getsockname()[1] for s in socks]
    finally:
        for s in socks:
            s.close()


def request(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, json.dumps(body).encode() if body is not None else None,
                     {"Content-Type": "application/json", **(headers or {})})
        with conn.getresponse() as r:
            return r.status, r.headers, json.loads(r.read())
    finally:
        conn.close()


class NeverStoredTest(unittest.TestCase):
    """真的開一個核心，照使用者的走法傳一次機密，再翻它寫過的每一個檔案和印出來的每一行。"""

    def test_secret_reaches_the_phone_and_no_file_or_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            data, log = Path(tmp) / "data", Path(tmp) / "core.log"
            port, remote = free_ports(2)
            env = {**os.environ, "ROOMS_DATA": str(data), "ROOMS_PORT": str(port), "ROOMS_REMOTE_PORT": str(remote),
                   "ROOMS_JUDGE": "off", "ROOMS_USER_ID": USER, "ROOMS_URL": f"http://127.0.0.1:{port}", "HOME": tmp,
                   "PYTHONPATH": str(ROOT)}
            with log.open("wb") as out:
                core = subprocess.Popen([sys.executable, "-m", "rooms.server"], env=env, stdout=out, stderr=out)
            try:
                for _ in range(100):
                    with contextlib.suppress(OSError):
                        request(port, "GET", "/api/overview")
                        break
                    time.sleep(0.05)
                auth = {"Authorization": "Bearer " + request(port, "POST", "/api/keys", {"as": USER, "identity": USER})[2]["result"]["key"]}
                sent = subprocess.run([sys.executable, "-m", "rooms.cli", "handoff", "--secret", "-", "--user"], cwd=ROOT,
                                      env=env, input=SECRET + "\n", capture_output=True, text=True, timeout=30)
                self.assertEqual(sent.returncode, 0, sent.stderr)
                self.assertNotIn(SECRET, sent.stdout + sent.stderr)
                overview = request(remote, "GET", "/api/overview", headers=auth)[2]["result"]
                self.assertEqual(len(overview["handoff"]), 1)
                self.assertNotIn(SECRET, json.dumps(overview, ensure_ascii=False))
                request(port, "POST", "/api/rooms", {"as": USER, "name": "房"})          # 逼核心把整份狀態存一次
                status, headers, got = request(remote, "GET", "/api/handoff", headers=auth)
                self.assertEqual((status, headers["Cache-Control"]), (200, "no-store"))
                self.assertEqual([(x["text"], x["secret"]) for x in got["result"]], [(SECRET, True)])
                self.assertEqual(request(remote, "POST", "/api/handoff/drop", {"id": overview["handoff"][0]}, auth)[2]["result"],
                                 {"dropped": True})
                self.assertEqual(request(remote, "GET", "/api/handoff", headers=auth)[2]["result"], [])
                request(port, "POST", "/api/handoff", {"as": "nobody", "text": SECRET, "secret": True})      # 被擋的也不能留
                request(port, "POST", "/api/rooms", {"as": USER, "name": "房二"})
            finally:
                core.terminate()
                core.wait(10)
            files = [p for p in Path(tmp).rglob("*") if p.is_file()]
            self.assertIn(data / "state.json", files)
            needles = [SECRET.encode(), json.dumps(SECRET)[1:-1].encode()]
            for path in files:
                content = path.read_bytes()
                self.assertFalse(any(n in content for n in needles), path)


class CoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.core = Core(tmp.name)

    def serve(self, remote=False):
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core, remote=remote))
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_port

    def bearer(self, who):
        return {"Authorization": "Bearer " + self.core.issue_key(USER, who)["key"]}

    def test_who_can_send(self):
        for sid in ("fix", "all", "host", "member"):
            self.core.register(sid, "claude", sid)
        self.core.set_global(USER, "fix", "maintainer", "維修")
        self.core.set_global(USER, "all", "resident", "常駐")
        self.core.create_room(USER, "房", "host")
        for sid in (USER, "fix", "all"):
            self.assertEqual(self.core.handoff_send(sid, "字", True)["minutes"], 10)
        for sid in ("host", "member", "", None):
            with self.assertRaises(RoomError) as refused:
                self.core.handoff_send(sid, "字")
            self.assertEqual(refused.exception.status, 403)

    def test_secret_only_for_pages_signed_in_with_the_user_key(self):
        self.core.register("fix", "claude", "修房")
        self.core.set_global(USER, "fix", "maintainer", "維修")
        secret = self.core.handoff_send("fix", SECRET, True)["id"]
        self.core.handoff_send("fix", "一般的字")
        local, remote = self.serve(), self.serve(remote=True)
        texts = lambda got: [x["text"] for x in got[2]["result"]]
        self.assertEqual(texts(request(remote, "GET", "/api/handoff", headers=self.bearer(USER))), [SECRET, "一般的字"])
        # 本機入口不驗證：誰都能說自己是使用者，只拿得到不機密的，也丟不掉機密的
        self.assertEqual(texts(request(local, "GET", f"/api/handoff?as={USER}")), ["一般的字"])
        self.assertEqual(request(local, "POST", "/api/handoff/drop", {"as": USER, "id": secret})[2]["result"], {"dropped": False})
        # 維修自己也讀不回來；一般鑰匙、沒鑰匙的都不行
        self.assertEqual(request(local, "GET", "/api/handoff?as=fix")[0], 403)
        self.assertEqual(request(remote, "GET", f"/api/handoff?as={USER}", headers=self.bearer("fix"))[0], 403)
        self.assertEqual(request(remote, "GET", f"/api/handoff?as={USER}")[0], 401)
        # 使用者身分的簽章不是用鑰匙登入的頁面
        with mock.patch.object(sigauth, "verify", return_value=USER):
            self.assertEqual(texts(request(remote, "GET", "/api/handoff", headers={"X-Rooms-Signature": "x"})), ["一般的字"])

    def test_only_the_user_sees_that_something_waits(self):
        self.core.register("member", "claude", "成員")
        self.core.handoff_send(USER, "字")
        self.assertEqual(len(self.core.overview(USER)["handoff"]), 1)
        self.assertEqual(self.core.overview("member")["handoff"], [])

    def test_gone_after_ten_minutes_by_the_clock(self):
        # 電腦睡著時計時器不會走，醒來看時鐘就知道過期了
        self.core.handoff_send(USER, SECRET, True)
        start = time.time()
        with mock.patch.object(handoff.time, "time", return_value=start + 9 * 60):
            self.assertEqual(len(self.core.handoff_waiting(USER, True)), 1)
        with mock.patch.object(handoff.time, "time", return_value=start + 10 * 60 + 1):
            self.assertEqual(self.core.handoff_waiting(USER, True), [])
            self.assertEqual(self.core.overview(USER)["handoff"], [])
        self.assertEqual(self.core._handoffs._items, {})

    def test_timer_frees_the_memory_and_tells_the_pages(self):
        with mock.patch.object(handoff, "MINUTES", 0.002):
            self.core.handoff_send(USER, SECRET, True)
        before = self.core.wait_for_overview_change(None, 0)
        self.assertNotEqual(self.core.wait_for_overview_change(before, 5), before)
        self.assertEqual(self.core._handoffs._items, {})

    def test_dropped_once_everywhere(self):
        key = self.core.handoff_send(USER, SECRET, True)["id"]
        self.assertEqual(self.core.handoff_drop(USER, key, True), {"dropped": True})
        self.assertEqual(self.core.handoff_drop(USER, key, True), {"dropped": False})
        self.assertEqual(self.core.handoff_waiting(USER, True), [])

    def test_limits(self):
        for bad in ("", "  \n", None, "字" * 30_000):
            with self.assertRaises(RoomError):
                self.core.handoff_send(USER, bad)
        for _ in range(handoff.MAX_WAITING):
            self.core.handoff_send(USER, "字")
        with self.assertRaises(RoomError):
            self.core.handoff_send(USER, "字")


class CommandTest(unittest.TestCase):
    """--secret 的內容不收指令列上的：會留在 shell 歷史、ps，agent 下的還會進它的對話紀錄。"""

    def test_secret_on_the_command_line_is_refused_before_sending(self):
        with mock.patch.object(cli, "call") as call, self.assertRaises(SystemExit) as refused:
            cli.main(["handoff", "--secret", SECRET, "--user"])
        call.assert_not_called()
        self.assertNotIn(SECRET, str(refused.exception))

    def test_typed_secret_is_not_shown(self):
        terminal = mock.Mock(isatty=lambda: True)
        with mock.patch.object(cli, "call", return_value={"secret": True, "minutes": 10}) as call, \
                mock.patch.object(sys, "stdin", terminal), mock.patch("getpass.getpass", return_value=SECRET), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["handoff", "--secret", "--user"])
        call.assert_called_once_with("POST", "/api/handoff", USER, text=SECRET, secret=True)
        self.assertNotIn(SECRET, out.getvalue())

    def test_plain_text_can_be_an_argument(self):
        with mock.patch.object(cli, "call", return_value={"secret": False, "minutes": 10}) as call, \
                contextlib.redirect_stdout(io.StringIO()):
            cli.main(["handoff", "一段字", "--session", "fix"])
        call.assert_called_once_with("POST", "/api/handoff", "fix", text="一段字", secret=False)


class ClipboardTest(unittest.TestCase):
    def run_with(self, os_name, returncode=0, env=None, found=()):
        with simulate(os_name), mock.patch.dict(os.environ, env or {}, clear=True), \
                mock.patch.object(clipboard.shutil, "which", return_value=None), \
                mock.patch.object(clipboard.paths, "find_bin", side_effect=lambda n: f"/usr/bin/{n}" if n in found else None), \
                mock.patch.object(clipboard.subprocess, "run", return_value=mock.Mock(returncode=returncode)) as run:
            got = clipboard.write(SECRET + "\n第二行")
        if run.called:
            self.assertNotIn(SECRET, " ".join(run.call_args.args[0]))         # 不在指令列上
            self.assertNotIn(SECRET, str(run.call_args.kwargs["env"]))
        return got, run

    @covers("rooms.clipboard.command", "rooms.clipboard.write", os="darwin")
    def test_macos(self):
        got, run = self.run_with("darwin")
        self.assertEqual(got, {"copied": True})
        self.assertEqual(run.call_args.args[0], ["/usr/bin/pbcopy"])
        self.assertEqual(run.call_args.kwargs["env"]["LC_ALL"], "en_US.UTF-8")
        self.assertEqual(run.call_args.kwargs["input"].decode(), SECRET + "\n第二行")

    @covers("rooms.clipboard.command", "rooms.clipboard.write", os="wsl")
    def test_wsl_writes_the_windows_clipboard_without_history(self):
        got, run = self.run_with("wsl")
        self.assertEqual(got, {"copied": True})
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[0], clipboard.POWERSHELL)                      # 系統服務的 PATH 裡沒有 Windows 的資料夾
        self.assertIn("CanIncludeInClipboardHistory", cmd[-1])
        self.assertEqual(run.call_args.kwargs["input"].decode(), SECRET + "\r\n第二行")

    @covers("rooms.clipboard.command", "rooms.clipboard.write", os="linux")
    def test_linux_wayland_and_x11(self):
        got, run = self.run_with("linux", env={"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0", "XDG_RUNTIME_DIR": "/run/user/1"},
                                 found=("wl-copy", "xclip"))
        self.assertEqual((got, run.call_args.args[0]), ({"copied": True}, ["/usr/bin/wl-copy"]))
        self.assertEqual(run.call_args.kwargs["env"]["TMPDIR"], "/run/user/1")
        for found, first in ((("xclip", "xsel"), "/usr/bin/xclip"), (("xsel",), "/usr/bin/xsel")):
            self.assertEqual(self.run_with("linux", env={"DISPLAY": ":0"}, found=found)[1].call_args.args[0][0], first)

    @covers("rooms.clipboard.command", "rooms.clipboard.write", os="linux")
    def test_linux_without_a_clipboard_says_what_to_install(self):
        got, run = self.run_with("linux", found=("xclip",))                  # 裝了，但小幫手看不到桌面
        run.assert_not_called()
        self.assertFalse(got["copied"])
        self.assertIn("xclip", got["why"])

    def test_failure_is_reported_without_the_text(self):
        got, _ = self.run_with("darwin", returncode=1)
        self.assertFalse(got["copied"])
        self.assertNotIn(SECRET, got["why"])

    @unittest.skipUnless(sys.platform.startswith("linux"), "用假的 xclip 真的跑一次")
    def test_real_process_gets_the_text_and_may_stay_in_the_background(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake, out = Path(tmp) / "xclip", Path(tmp) / "out"
            # 跟真的一樣：收完就留一個背景程式抓著輸出不放，write 不能等它
            fake.write_text(f"#!/bin/sh\ncat > {out}\nsleep 15 &\n")
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            with simulate("linux"), mock.patch.dict(os.environ, {"DISPLAY": ":0", "WAYLAND_DISPLAY": "", "PATH": f"{tmp}:/usr/bin:/bin"}):
                start = time.monotonic()
                self.assertEqual(clipboard.write(SECRET), {"copied": True})
                self.assertLess(time.monotonic() - start, 5)
            self.assertEqual(out.read_text(encoding="utf-8"), SECRET)


if __name__ == "__main__":
    unittest.main()
