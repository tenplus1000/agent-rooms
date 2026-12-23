"""剪貼簿同步，電腦 → 手機：三種系統怎麼看、標成機密的不送、手機寫進來的不送回去、開關、只在有手機收的時候看。"""
import base64
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from tests.platforms import covers, simulate

from rooms import clipwatch, notifications
from rooms.core import USER, Core
from rooms.server import make_handler

TEXT = "k3y-楓葉 $x`\n第二行"


def b64(text):
    return base64.b64encode(text.encode()).decode()


def wait_for(check, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(.02)
    return False


class FakeWatcher(clipwatch.Watcher):
    """不連核心，記下送了什麼。"""

    def __init__(self, wanted=True):
        super().__init__()
        self.sent, self.want = [], wanted

    def _core(self, method, body=None):
        if method == "GET":
            return {"wanted": self.want}
        self.sent.append(body["text"])
        return {"sent": True}


class SourcesTest(unittest.TestCase):
    def sources(self, os_name, env=None, found=()):
        with simulate(os_name), mock.patch.dict(os.environ, env or {}, clear=True), \
                mock.patch.object(clipwatch.shutil, "which", return_value=None), \
                mock.patch.object(clipwatch.paths, "find_bin", side_effect=lambda n: f"/usr/bin/{n}" if n in found else None):
            return clipwatch.sources()

    @covers("rooms.clipwatch.sources", os="darwin")
    def test_macos_asks_for_the_concealed_mark(self):
        (kind, cmd), = self.sources("darwin")
        self.assertEqual((kind, cmd[0]), ("lines", "/usr/bin/osascript"))
        self.assertIn("org.nspasteboard.ConcealedType", cmd[-1])

    @covers("rooms.clipwatch.sources", os="wsl")
    def test_wsl_reads_the_windows_clipboard(self):
        (kind, cmd), = self.sources("wsl")
        self.assertEqual((kind, cmd[0]), ("lines", clipwatch.clipboard.POWERSHELL))
        for mark in ("ExcludeClipboardContentFromMonitorProcessing", "CanIncludeInClipboardHistory", "Clipboard Viewer Ignore"):
            self.assertIn(mark, cmd[-1])
        self.assertNotIn('"', cmd[-1])              # 雙引號經過 WSL 到 Windows 會被拆掉

    @covers("rooms.clipwatch.sources", os="linux")
    def test_linux_wayland_first_then_x11(self):
        both = {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}
        self.assertEqual([k for k, _ in self.sources("linux", both, ("wl-paste", "xclip"))], ["wayland", "x11"])
        self.assertEqual(self.sources("linux", {"DISPLAY": ":0"}, ("xsel",)), [])     # xsel 看不到機密標記
        self.assertEqual(self.sources("linux", {}, ("wl-paste", "xclip")), [])

    def test_the_page_says_what_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(clipwatch, "SETTING", tmp + "/s.json"), \
                mock.patch.object(clipwatch, "sources", return_value=[]):
            self.assertIn("xclip", clipwatch.view()["why"])
            self.assertEqual(clipwatch.set_enabled(False), {"on": False})


@unittest.skipUnless(sys.platform.startswith("linux"), "用假的剪貼簿程式真的跑一次")
class RealProcessTest(unittest.TestCase):
    """假的 wl-paste、xclip、osascript、powershell，其餘都是真的程式。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(clipwatch, "SETTING", str(self.tmp / "setting.json")).start()

    def program(self, name, text):
        path = self.tmp / name
        path.write_text("#!/bin/sh\n" + text, encoding="utf-8")
        path.chmod(0o755)
        return str(path)

    def watch(self, sources, wanted=True):
        w = FakeWatcher(wanted)
        mock.patch.object(clipwatch, "sources", lambda: sources).start()
        w.step()
        self.addCleanup(lambda: w.running and w.stop())
        return w

    @covers("rooms.clipwatch.Watcher._lines", os=("darwin", "wsl"))
    def test_lines_are_sent_and_marked_ones_are_not(self):
        exe = self.program("fake", f"echo ready; echo; echo {b64(TEXT)}; echo -; echo not-base64; echo {b64('下一段')}; sleep 30\n")
        for os_name in ("darwin", "wsl"):
            with self.subTest(os_name), simulate(os_name):
                w = self.watch([("lines", [exe])])
                self.assertTrue(wait_for(lambda: len(w.sent) == 2))
                self.assertEqual(w.sent, [TEXT, "下一段"])
                proc = w.proc
                w.stop()
                self.assertTrue(wait_for(lambda: proc.poll() is not None))

    @covers("rooms.clipwatch.Watcher._lines", os="linux")
    def test_wayland_skips_what_was_there_and_secrets(self):
        # 假的 --watch：照真的做法，每變一次跑一次後面那段，內容在標準輸入；第一次是目前的內容
        fake = self.program("wl-paste", """
if [ "$1" = --list-types ]; then cat "$(dirname "$0")/types" 2>/dev/null; exit; fi
shift 3; D=$(dirname "$0")
printf 'already there' | "$@"
sleep 1.3
printf 'k3y-楓葉 $x`\\n第二行' | "$@"
printf secret-new | CLIPBOARD_STATE=sensitive "$@"
echo x-kde-passwordManagerHint > "$D/types"; printf secret-old | "$@"; rm "$D/types"
printf last | "$@"
sleep 30
""")
        with simulate("linux"):
            w = self.watch([("wayland", [fake, "--type", "text", "--watch", "sh", "-c", clipwatch.WAYLAND_SCRIPT, fake])])
            self.assertTrue(wait_for(lambda: "last" in w.sent))
        self.assertEqual(w.sent, [TEXT, "last"])

    @covers("rooms.clipwatch.sources", os="linux")
    def test_x11_and_falling_back_to_it(self):
        clip, kinds = self.tmp / "clip", self.tmp / "kinds"
        clip.write_text("already there", encoding="utf-8")
        kinds.write_text("TARGETS\nUTF8_STRING\n")
        fake = self.program("xclip", f'if [ "$5" = TARGETS ]; then cat {kinds}; else cat {clip}; fi\n')
        gone = self.program("wl-paste", "exit 1\n")              # GNOME 不給看，馬上結束：換 X11
        with simulate("linux"):
            w = self.watch([("wayland", [gone]), ("x11", [fake, "-selection", "clipboard", "-o"])])
            time.sleep(1.2)
            clip.write_text(TEXT, encoding="utf-8")
            self.assertTrue(wait_for(lambda: w.sent == [TEXT]))
            kinds.write_text("TARGETS\nUTF8_STRING\nx-kde-passwordManagerHint\n")
            clip.write_text("secret", encoding="utf-8")
            time.sleep(1.3)
            kinds.write_text("TARGETS\nimage/png\n")
            time.sleep(1.2)
        self.assertEqual(w.sent, [TEXT])

    def test_only_while_switched_on_and_a_phone_takes_part(self):
        exe = self.program("fake", "echo ready; sleep 30\n")
        w = self.watch([("lines", [exe])], wanted=False)
        self.assertIsNone(w.running)
        w.want = True
        w.step()
        self.assertTrue(wait_for(lambda: w.proc is not None))
        proc = w.proc
        clipwatch.set_enabled(False)
        w.step()
        self.assertIsNone(w.running)
        self.assertTrue(wait_for(lambda: proc.poll() is not None))
        clipwatch.set_enabled(True)
        w.step()
        self.assertIsNotNone(w.running)


class LoopTest(unittest.TestCase):
    def test_what_the_phone_sent_does_not_go_back(self):
        w = FakeWatcher()
        with mock.patch.object(clipwatch, "WATCHER", w), \
                mock.patch.object(clipwatch.clipboard, "write", return_value={"copied": True}):
            self.assertEqual(clipwatch.write("a\nb"), {"copied": True})
            w.seen("a\r\nb")
            self.assertEqual(w.sent, [])
            w.seen("a\nb")                       # 之後在電腦上自己再複製同一段：照送
            self.assertEqual(w.sent, ["a\nb"])
            clipwatch.write("later")
            with mock.patch.object(clipwatch.time, "monotonic", return_value=time.monotonic() + clipwatch.ECHO + 1):
                w.seen("later")
            self.assertEqual(w.sent, ["a\nb", "later"])

    def test_echo_seen_while_still_writing(self):
        w = FakeWatcher()
        with mock.patch.object(clipwatch, "WATCHER", w), \
                mock.patch.object(clipwatch.clipboard, "write", side_effect=lambda t: w.seen(t) or {"copied": True}):
            clipwatch.write("text")
        w.seen("text")
        self.assertEqual(w.sent, ["text"])

    def test_one_copy_written_several_times_and_text_nobody_wants(self):
        w = FakeWatcher()
        for text in ("a", "a", "  \n", "字" * 30_000, "b"):
            w.seen(text)
        self.assertEqual(w.sent, ["a", "b"])

    def test_a_stopped_core_is_silent(self):
        w = clipwatch.Watcher("http://127.0.0.1:9")
        with mock.patch("sys.stderr") as err, mock.patch("sys.stdout") as out:
            w.seen(TEXT)
            self.assertFalse(w.wanted())
        self.assertFalse(err.write.called or out.write.called)


class CoreTest(unittest.TestCase):
    """核心：內容只在記憶體，只從帶使用者鑰匙、自己要剪貼簿的常駐連線出去。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.core = Core(tmp.name)
        self.core._push = False
        self.key = self.core.issue_key(USER, USER)["key"]
        self.local, self.remote = self.serve(False), self.serve(True)

    def serve(self, remote):
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core, remote=remote))
        threading.Thread(target=server.serve_forever, args=(.01,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_port

    def request(self, port, method, body=None, headers=None, who=USER):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(conn.close)
        conn.request(method, f"/api/clipboard?as={who}", json.dumps(body) if body else None,
                     {"Content-Type": "application/json", **(headers or {})})
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read()).get("result")

    def phone(self, query="?clipboard=1", last=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.remote, timeout=3)
        self.addCleanup(conn.close)
        conn.request("GET", "/api/notifications" + query,
                     headers={"Authorization": "Bearer " + self.key, **({"Last-Event-ID": last} if last else {})})
        stream = conn.getresponse()
        self.addCleanup(stream.close)
        stream.readline()
        cursor = stream.readline().decode().strip().removeprefix("id: ")
        stream.readline()
        return stream, cursor

    def event(self, stream):
        rows = {}
        while (line := stream.readline().decode().rstrip("\n")):
            name, _, value = line.partition(": ")
            rows[name] = value
        return rows

    def test_from_the_computer_to_the_phone(self):
        self.assertEqual(self.request(self.local, "GET"), (200, {"wanted": False}))
        stream, start = self.phone()
        self.assertEqual(self.request(self.local, "GET"), (200, {"wanted": True}))
        self.assertEqual(self.request(self.local, "POST", {"text": TEXT}), (200, {"sent": True}))
        got = self.event(stream)
        self.assertEqual((got["event"], json.loads(got["data"])), ("clipboard", {"text": TEXT}))
        self.core.notifications.publish({"room": "R1"})
        self.assertNotIn("event", self.event(stream))
        # 斷線重連只補最新一段；已經收過的不再送
        self.core.clipboard_publish(USER, "newer")
        again, _ = self.phone(last=start)
        seen = [self.event(again), self.event(again)]
        self.assertEqual([json.loads(e["data"]) for e in seen], [{"room": "R1"}, {"text": "newer"}])
        done, _ = self.phone(last=seen[-1]["id"])
        self.core.notifications.publish({"room": "R2"})
        self.assertEqual(json.loads(self.event(done)["data"]), {"room": "R2"})

    def test_an_older_app_is_not_sent_what_it_cannot_read(self):
        stream, _ = self.phone("")
        self.assertFalse(self.core.clipboard_wanted(USER)["wanted"])
        self.core.clipboard_publish(USER, TEXT)
        self.core.notifications.publish({"room": "R1"})
        self.assertEqual(json.loads(self.event(stream)["data"]), {"room": "R1"})

    def test_who_can_and_nothing_is_stored(self):
        auth = {"Authorization": "Bearer " + self.key}
        for method, body in (("GET", None), ("POST", {"text": TEXT})):
            self.assertEqual(self.request(self.remote, method, body, auth)[0], 403)       # 只有本機的小幫手
            self.assertEqual(self.request(self.local, method, body, who="agent")[0], 403)
        self.assertEqual(self.request(self.local, "POST", {"text": "字" * 30_000})[0], 400)
        stream, _ = self.phone()
        self.request(self.local, "POST", {"text": TEXT})
        self.event(stream)
        self.core.create_room(USER, "房")                 # 逼核心把整份狀態存一次
        self.assertTrue(wait_for(lambda: "sent clipboard" in (self.core.data / "notifications.log").read_text()))
        for path in self.core.data.rglob("*"):
            if path.is_file():
                self.assertNotIn("k3y", path.read_text(encoding="utf-8", errors="replace"), path)
        self.assertNotIn("k3y", json.dumps(self.core.overview(USER), ensure_ascii=False))

    def test_gone_after_ten_minutes(self):
        feed = self.core.notifications
        feed.publish_clip(TEXT)
        self.assertEqual(feed.clip_between(0, 1), (1, TEXT))
        with mock.patch.object(notifications.time, "time", return_value=time.time() + 601):      # 電腦睡過頭
            self.assertIsNone(feed.clip_between(0, 1))
        with mock.patch.object(notifications, "CLIP_MINUTES", .001):
            feed.publish_clip(TEXT)
        self.assertTrue(wait_for(lambda: feed.clip is None))


if __name__ == "__main__":
    unittest.main()
