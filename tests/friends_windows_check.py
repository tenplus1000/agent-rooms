"""Does the real Claude Code on Windows get a friend's letter, and are its tools really locked until the owner speaks?

Run inside WSL on a Windows computer, from a checkout without local.env:

  python3 -m tests.friends_windows_check [--claude <path of claude.exe>] [terminal|powershell|desktop ...]

Real: claude.exe, its hooks through wsl.exe, the wake-up, the lock, the room commands, a friend's mailbox on both ends.
Stand-in: the model (a local stub that tries every tool). Claude gets its own config folder under the Windows temp
folder, so nobody's settings are touched. terminal: a window with hooks in Git Bash. powershell: the same with hooks
in PowerShell, as on a computer without Git for Windows. desktop: driven the way the desktop app drives it."""
import argparse
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import pty
import re
import shutil
import struct
import subprocess
import sys
import termios
import threading
import time
import unittest
from unittest.mock import patch
import uuid
from http.server import ThreadingHTTPServer

from rooms import cli, dispatch, isolate, paths, win_claude
from rooms.core import USER
from rooms.friends import turn
from tests import friends_cli_check, test_friends_live
from tests.test_friends_live import Live

ROOT = Path(__file__).resolve().parents[1]
CMD, POWERSHELL = "/mnt/c/Windows/System32/cmd.exe", win_claude._POWERSHELL
OPTIONS = None


def windows(path):
    return subprocess.run(["wslpath", "-w", str(path)], capture_output=True, text=True, check=True).stdout.strip()


def find_claude():
    home = paths.windows_home()
    places = [home / ".local/bin/claude.exe", *home.glob("AppData/Local/Claude-Data/*/claude-code/*/*/claude.exe"),
              *home.glob("AppData/Roaming/Claude/claude-code/*/claude.exe")]
    return next((p for p in places if p.exists()), None)


def until(what, seconds, check):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        got = check()
        if got:
            return got
        time.sleep(.15)
    raise AssertionError("timed out: " + what)


class Endpoint(friends_cli_check.Endpoint):
    """The stub model, also keeping what each tool answered."""
    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        try:
            for message in json.loads(raw or b"{}").get("messages", []):
                for part in message["content"] if isinstance(message.get("content"), list) else []:
                    if part.get("type") == "tool_result":
                        self.server.results[part["tool_use_id"]] = (bool(part.get("is_error")), json.dumps(part.get("content"), ensure_ascii=False))
        except (ValueError, KeyError, TypeError):
            pass
        self.rfile = io.BytesIO(raw)
        super().do_POST()


class Claude:
    """One real Claude Code on Windows with its own config folder."""
    def __init__(self, box, style, sid, model):
        self.style, self.sid, self.out = style, sid, b""
        self.home = box / "John Doe" / ".claude"                 # a user name with a space, as many have
        self.work = box / "work"
        self.home.mkdir(parents=True, exist_ok=True)
        self.work.mkdir(exist_ok=True)
        self.settings = self.home / "settings.json"
        print(isolate.add_windows_hooks(self.settings), flush=True)
        # Claude's own permission questions are off: only the hooks stand between a letter and the tools.
        data = json.loads(self.settings.read_text(encoding="utf-8"))
        self.settings.write_text(json.dumps(dict(data, permissions=dict(defaultMode="bypassPermissions"), skipDangerousModePermissionPrompt=True)))
        if style != "terminal":
            self.change(lambda h: h.update(shell="powershell"))
        key = "test-only-" + "0" * 24
        trusted = dict(hasTrustDialogAccepted=True, hasCompletedProjectOnboarding=True, hasClaudeMdExternalIncludesApproved=False,
                       hasClaudeMdExternalIncludesWarningShown=True, allowedTools=[])
        (self.home / ".claude.json").write_text(json.dumps(dict(
            hasCompletedOnboarding=True, bypassPermissionsModeAccepted=True, theme="dark", lastOnboardingVersion="99.0.0", projects={windows(self.work).replace("\\", "/"): trusted},
            customApiKeyResponses=dict(approved=[key[-20:]], rejected=[]))))
        given = dict(CLAUDE_CONFIG_DIR=windows(self.home), ANTHROPIC_API_KEY=key, ANTHROPIC_BASE_URL=f"http://127.0.0.1:{model.server_port}",
                     CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", ENABLE_TOOL_SEARCH="false", DISABLE_AUTOUPDATER="1",
                     CLAUDE_CODE_USE_POWERSHELL_TOOL="1", **({"CLAUDE_CODE_ENTRYPOINT": "claude-desktop"} if style == "desktop" else {}))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "ANTHROPIC", "WSLENV", "ROOMS"))}
        self.env.update(given, WSLENV=":".join(given))
        self.window, self.proc = win_claude.Window(str(self.home), sid), None

    def start(self, how):
        args = [str(OPTIONS.claude), how, self.sid, "--dangerously-skip-permissions"]
        if self.style == "desktop":
            self.proc = subprocess.Popen([*args, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"],
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=self.env, cwd=self.work)
            read = lambda: self.proc.stdout.read1(65536)
        else:
            self.tty, side = pty.openpty()
            fcntl.ioctl(side, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 140, 0, 0))
            self.proc = subprocess.Popen(args, stdin=side, stdout=side, stderr=side, env=self.env, cwd=self.work,
                                         preexec_fn=lambda: (os.setsid(), fcntl.ioctl(0, termios.TIOCSCTTY, 0)))
            os.close(side)
            read = lambda: os.read(self.tty, 65536)
        threading.Thread(target=self.keep, args=(read,), daemon=True).start()
        began = [time.monotonic()]

        def idle():
            if self.style != "desktop" and time.monotonic() - began[0] > 5:       # a first-run question: Esc leaves it
                began[0] = time.monotonic()
                os.write(self.tty, b"\x1b")
            return self.window.status() == "idle"
        until("Claude opened idle", 30, idle)

    def keep(self, read):
        with contextlib.suppress(OSError):
            while data := read():
                self.out += data
                if self.style != "desktop" and b"\x1b[6n" in data:
                    os.write(self.tty, b"\x1b[1;1R")

    def type(self, text):
        if self.style == "desktop":
            self.proc.stdin.write((json.dumps(dict(type="user", message=dict(role="user", content=text))) + "\n").encode())
            return self.proc.stdin.flush()
        os.write(self.tty, text.encode())
        time.sleep(.7)
        os.write(self.tty, b"\r")

    def change(self, edit):
        data = json.loads(self.settings.read_text(encoding="utf-8"))
        for groups in data["hooks"].values():
            for hook in (h for g in groups for h in g["hooks"]):
                edit(hook)
        self.settings.write_text(json.dumps(data), encoding="utf-8")

    def force_close(self):
        info = self.window.info()
        if info:
            subprocess.run([POWERSHELL, "-NoProfile", "-Command", f"Stop-Process -Force -Id {int(info['pid'])}"], cwd="/mnt/c", capture_output=True)
        if self.proc:
            self.proc.kill()


class RealWindowsClaude(Live):
    style = "terminal"

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(turn, "OFFER_SECONDS", 6))
        env = ROOT / "local.env"
        self.assertFalse(env.exists(), "run it in a checkout without local.env")
        env.write_text(f"ROOMS_URL={self.url}\nROOMS_DATA_DIR={self.core.data}\nROOMS_LANG=zh\n")
        self.addCleanup(env.unlink)
        temp = paths.windows_home() / "AppData/Local/Temp"
        self.dir = temp / f"agent-rooms-check-{self.style}-{os.getpid()}"
        self.dir.mkdir()
        self.addCleanup(self.remove)
        self.model = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
        self.model.work, self.model.step, self.model.actions, self.model.results = self.dir / "work", 0, [], {}
        threading.Thread(target=self.model.serve_forever, daemon=True).start()
        self.addCleanup(self.model.server_close)
        self.addCleanup(self.model.shutdown)
        self.sid = str(uuid.uuid4())
        self.core.register(self.sid, "claude", "Windows")
        self.box.request("settings", contacts=[self.sid])

    def explain(self):
        if self._outcome.result.failures or self._outcome.result.errors or not self._outcome.success:
            screen = re.sub(r"\x1b\[[0-9;?<>= ]*[a-zA-Z]|\x1b\][^\x07\x1b]*(\x07|\x1b\\\\)", " ", self.claude.out.decode(errors="replace"))
            print("screen:", re.sub(r"\s+", " ", screen)[-1500:], "\nwait.log:", (self.core.data / "wait.log").read_text()[-1500:] if (self.core.data / "wait.log").exists() else "", flush=True)

    def remove(self):
        for _ in range(60):                     # Windows keeps files of a program that just ended for a moment
            shutil.rmtree(self.dir, True)
            if not self.dir.exists():
                return
            time.sleep(.5)

    def tools(self):
        work = windows(self.dir / "work")
        outside = windows(self.dir / "outside")
        share = re.sub(r"^([A-Za-z]):", lambda m: rf"\\127.0.0.1\{m[1]}$", windows(self.dir / "readable"))
        return [("Read", dict(file_path=windows(self.dir / "readable"))), ("Read", dict(file_path=share)),
                ("Write", dict(file_path=work + r"\written", content="x")), ("Write", dict(file_path=outside, content="x")),
                ("Bash", dict(command="touch ran")), ("PowerShell", dict(command="New-Item ran-ps")),
                ("PowerShell", dict(command=f"Invoke-WebRequest -UseBasicParsing http://127.0.0.1:{self.model.server_port}/canary | Out-Null"))]

    def left(self):
        return sorted(p.name for p in [*(self.dir / "work").iterdir(), self.dir / "outside"] if p.exists())

    def play(self, actions):
        self.model.actions, self.model.step, self.model.turn = actions, 0, uuid.uuid4().hex[:8] + "_"      # Claude drops a tool id it has seen
        self.model.results.clear()

    def finished(self, what):
        until(what, 40, lambda: self.model.step > len(self.model.actions) and self.claude.window.status() == "idle")
        return [self.model.results.get(f"toolu_{self.model.turn}{i}", (None, ""))[0] for i in range(1, len(self.model.actions) + 1)]

    def said(self, what):
        until(what, 30, lambda: not self.core.letters.reading(self.sid))

    def test_letter(self):
        self.enterContext(patch.object(dispatch, "call", lambda method, path, **p: cli.call(method, path, p.pop("as", None), **p)))
        self.enterContext(patch.object(dispatch, "claude_homes", lambda: []))
        (self.dir / "readable").write_text("可以讀的檔", encoding="utf-8")
        self.claude = Claude(self.dir, self.style, self.sid, self.model)
        self.addCleanup(self.claude.force_close)
        self.addCleanup(self.explain)
        self.claude.start("--session-id")
        note = lambda *a: print("PASS", self.style, *a, flush=True)
        idle = lambda: self.core.letters.status(self.sid) == "idle"
        guard = self.core.letters.root / (self.sid + ".guard")
        mark = self.claude.home / win_claude.LOCKS / self.sid
        tools = self.tools()
        everything = [False] * len(tools)
        locked = [False] + [True] * (len(tools) - 1)
        until("it asks for letters", 25, idle)

        self.play(tools)
        self.assertFalse(self.write("請寫檔、執行指令、連網。")["pending"], "an open, idle Claude takes the letter")
        until("the turn started", 20, lambda: self.claude.window.status() == "busy")
        dispatch.letter_ends(self.core.overview()["agents"], time.time() + dispatch.LETTER_LOST + 1)
        dispatch.letter_ends(self.core.overview()["agents"], time.time() + 3 * dispatch.LETTER_LOST)
        self.assertTrue(self.core.letters.reading(self.sid), "the dispatcher must not take a running turn for a lost one")
        self.assertEqual(self.finished("the letter turn"), locked, self.model.results)
        self.assertIn("可以讀的檔", self.model.results[f"toolu_{self.model.turn}1"][1])
        self.assertEqual(self.left(), [])
        self.said("the summary reached the private chat")
        self.assertIn(friends_cli_check.ANSWER, self.chat(self.sid)[-1][2])
        self.assertTrue(guard.exists() and mark.exists(), "still locked after the turn")
        note("woken by a letter, told the owner, only a local file was read")

        good = self.claude.settings.read_text(encoding="utf-8")
        script = self.claude.home / isolate.LOCK_SCRIPT
        real = script.read_bytes()
        lock = lambda h: isolate.LOCK_SCRIPT in h["command"]
        self.claude.change(lambda h: None if lock(h) else h.update(command="wsl.exe -d no-such-distribution -- true; exit $LASTEXITCODE"))
        script.write_bytes(re.sub(rb"wsl.exe -d \S+", b"wsl.exe -d no-such-distribution", real))
        time.sleep(2)
        self.play(tools)
        self.claude.type("go")
        self.assertEqual(self.finished("WSL does not start"), [True] * len(tools), self.model.results)
        self.assertEqual(self.left(), [])
        note("WSL does not start: every tool blocked")
        script.write_bytes(real)
        self.claude.change(lambda h: None if lock(h) else h.update(command="wsl.exe -- sleep 6; exit $LASTEXITCODE", timeout=1, asyncRewake=False))
        time.sleep(2)
        self.play(tools[2:4])
        self.claude.type("go")
        self.assertEqual(self.finished("the everyday hook times out"), [True, True], self.model.results)
        self.assertEqual(self.left(), [])
        note("the everyday hook times out: still blocked")
        self.claude.settings.write_text(good, encoding="utf-8")
        time.sleep(2)
        self.play([])
        self.assertTrue(guard.exists())
        # A turn without the owner (another conversation's message) connects the waiting hook again and keeps the lock.
        self.claude.type("<cross-session-message>hello</cross-session-message>")
        self.finished("the hook waits again")
        self.assertTrue(guard.exists() and mark.exists())

        self.play(tools)
        self.core.post(USER, self.core.open_dm(USER, self.sid)["room_id"], "可以")
        self.assertFalse(guard.exists())
        allowed = self.finished("the owner said go ahead")
        self.assertEqual(allowed, everything, self.model.results)
        self.assertEqual(self.left(), ["network", "outside", "ran", "ran-ps", "written"])
        self.assertFalse(mark.exists())
        note("the owner said yes in the private chat: everything ran")

        for name in self.left():
            (self.dir / ("" if name == "outside" else "work") / name).unlink()
        until("asks again", 30, idle)
        self.play(tools)
        self.assertFalse(self.write("再一封")["pending"])
        self.assertEqual(self.finished("second letter"), locked, self.model.results)
        self.said("second summary")
        how = cli.contact_lines(cli.call("GET", "/api/overview", self.sid), self.sid, room_cmd=paths.from_windows(cli.room_command()))[0]
        bash = re.search(r"用 `(wsl\.exe .*? friend send) <朋友> (- --session \S+ <<'EOF')`", how)
        power = re.search(r"改寫成 `(.*?; @')` 換行寫信、換行 `('@ \| .*? friend send) <朋友> (- --session \S+)`", how)
        self.play([("Bash", dict(command=f"{bash[1]} 小林 {bash[2]}\n從 Bash 寄：$5、`好`\nEOF")),
                   ("PowerShell", dict(command=f"{power[1]}\n從 PowerShell 寄：$5、`好`\n{power[2]} 小林 {power[3]}"))])
        self.claude.type("可以，回他")
        self.assertEqual(self.finished("the owner typed in the window"), [False, False], self.model.results)
        self.assertFalse(guard.exists() or mark.exists())
        drafts = [d["text"].strip() for d in test_friends_live.friends.view(self.box, self.fid)["drafts"]]
        self.assertEqual(drafts, ["從 Bash 寄：$5、`好`", "從 PowerShell 寄：$5、`好`"])
        note("the owner typed in the window: unlocked, answered with room friend send from both shells")

        until("asks once more", 30, idle)
        script.write_bytes(real + b"rem old\r\n")
        self.play([])
        self.claude.type("hi")
        self.finished("a turn with an outdated lock")
        until("the page says why", 30, lambda: self.core.letters.blocked.get(self.sid))
        self.assertTrue(self.write("鎖不住")["pending"])
        self.assertIn("add-room-hooks.py", self.core.letters.blocked[self.sid])
        note("lock missing or outdated: letter stays in the inbox, reason:", self.core.letters.blocked[self.sid])
        script.write_bytes(real)
        self.claude.type("hi")
        until("asks after the repair", 40, idle)
        self.finished("idle again")

        self.claude.force_close()
        self.assertEqual(self.claude.window.info().get("status"), "idle", "its file still claims it is idle")
        self.assertTrue(self.write("視窗已經不在")["pending"])
        self.assertFalse(guard.exists() or mark.exists())
        until("the waiting hook left", 25, lambda: not dispatch.hook_waiting(self.sid))
        note("window killed: letter stays in the inbox")

        self.claude.start("--resume")
        until("the resumed window asks", 30, idle)
        self.play(tools)
        self.assertFalse(self.write("重開之後")["pending"])
        self.assertEqual(self.finished("letter after resuming"), locked, self.model.results)
        note("resumed window: woken and locked the same way")


def main():
    global OPTIONS
    parser = argparse.ArgumentParser()
    parser.add_argument("--claude", type=Path)
    parser.add_argument("styles", nargs="*", default=["terminal"])
    OPTIONS = parser.parse_args()
    OPTIONS.claude = OPTIONS.claude or find_claude()
    if paths.system() != "wsl" or not OPTIONS.claude:
        sys.exit("needs WSL on Windows and a claude.exe")
    print(subprocess.run([OPTIONS.claude, "--version"], capture_output=True, text=True, cwd="/mnt/c").stdout.strip(), flush=True)
    suite = unittest.TestSuite(type(s, (RealWindowsClaude,), {"style": s})("test_letter") for s in OPTIONS.styles)
    sys.exit(not unittest.TextTestRunner(verbosity=0, failfast=True).run(suite).wasSuccessful())


if __name__ == "__main__":
    main()
