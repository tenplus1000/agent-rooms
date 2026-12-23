"""剪貼簿同步，電腦 → 手機：看著這台電腦的剪貼簿，有新複製的文字就交給核心，由手機的常駐連線帶走（docs/mobile-app.md）。

本機小幫手（rooms/local.py）在背景跑。只有開關開著、而且有手機在收的時候才看；開始看之前就在剪貼簿裡的不送。
密碼管理程式標了「不要讓別人看」的不送。內容不寫檔、不印 log，也不放在指令列。

每個系統的看法都一樣：開一個一直跑著的小程式，剪貼簿每變一次印一行——文字印 base64，不能送的印 "-"。
空行是心跳，用來發現小幫手已經不在了。X11 沒有變動通知，改由這裡每秒問一次。
"""
import base64
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.request

from rooms import clipboard, paths
from rooms.handoff import MAX_BYTES
from rooms.i18n import tr

CORE = os.environ.get("ROOMS_URL", "http://127.0.0.1:8775")
SETTING = os.path.join(os.path.expanduser(os.environ.get("ROOMS_STATE_DIR", "~/.local/state/agent-rooms")), "clipboard_sync.json")
ASK_EVERY = 5          # 秒：開關改了、手機來了，多久內開始或停下
RETRY = 60             # 看剪貼簿的程式自己結束了，隔多久再試
SAME_COPY = 2          # 有些程式複製一次會寫好幾遍：這幾秒內一樣的字算同一次
SETTLE = 1             # wl-paste 一開始就會報目前的內容，這段時間內的不是新複製的
ECHO = 10              # 手機傳來、我們自己寫進剪貼簿的，這幾秒內看到同一段就不送回去
HINT = "x-kde-passwordManagerHint"       # Linux 的密碼管理程式放的標記（KeePassXC、KDE）

# 序號每次變動都加一，不用打開剪貼簿就知道有沒有變。標記的意思：
#   ExcludeClipboardContentFromMonitorProcessing、Clipboard Viewer Ignore：有這個格式就不該看
#   CanIncludeInClipboardHistory、CanUploadToCloudClipboard：值是 0 代表不進歷程記錄、不同步到別的裝置
WINDOWS_SCRIPT = (
    "$ErrorActionPreference='Stop'; Add-Type -AssemblyName System.Windows.Forms; $q=[char]34; "
    "$w=Add-Type -Namespace Rooms -Name Clip -PassThru -MemberDefinition "
    "('[DllImport('+$q+'user32.dll'+$q+')] public static extern uint GetClipboardSequenceNumber();'); "
    "$o=New-Object IO.StreamWriter ([Console]::OpenStandardOutput()); $o.AutoFlush=$true; "
    "function Zero($d,$f){ if(-not $d.GetDataPresent($f,$false)){return $false}; $v=$d.GetData($f,$false); "
    "if($v -is [IO.Stream]){$b=New-Object byte[] 4; [void]$v.Read($b,0,4); return [BitConverter]::ToInt32($b,0) -eq 0}; return $true }; "
    "$last=$w::GetClipboardSequenceNumber(); $beat=0; $o.WriteLine('ready'); "
    "while($true){ Start-Sleep -Milliseconds 400; if(++$beat -ge 12){$beat=0; $o.WriteLine('')}; "
    "$n=$w::GetClipboardSequenceNumber(); if($n -eq $last){continue}; "
    "for($i=0;$i -lt 5;$i++){ try{ $line=''; $d=[Windows.Forms.Clipboard]::GetDataObject(); if($d){ "
    "if($d.GetDataPresent('ExcludeClipboardContentFromMonitorProcessing',$false) -or $d.GetDataPresent('Clipboard Viewer Ignore',$false) "
    "-or (Zero $d 'CanIncludeInClipboardHistory') -or (Zero $d 'CanUploadToCloudClipboard')){$line='-'} "
    "elseif($d.GetDataPresent('UnicodeText',$true)){ $t=[string]$d.GetData('UnicodeText',$true); "
    "$line=[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($t)) } }; "
    "$last=$n; if($line){$o.WriteLine($line)}; break }catch{ Start-Sleep -Milliseconds 100 } }; $last=$n }")

# pbpaste 看不到標記，也不知道有沒有變，所以直接問系統的剪貼簿（osascript 每台 mac 都有）
MAC_SCRIPT = """
ObjC.import('AppKit');
const out = $.NSFileHandle.fileHandleWithStandardOutput, board = $.NSPasteboard.generalPasteboard;
const say = line => out.writeData($(line + '\\n').dataUsingEncoding($.NSUTF8StringEncoding));
const hidden = ['org.nspasteboard.ConcealedType', 'org.nspasteboard.TransientType', 'com.agilebits.onepassword'];
let last = board.changeCount, beat = 0;
say('ready');
while (true) {
  delay(0.4);
  if (++beat >= 12) { beat = 0; say(''); }
  const now = board.changeCount;
  if (now === last) continue;
  last = now;
  const types = ObjC.deepUnwrap(board.types) || [];
  if (types.some(t => hidden.includes(t))) { say('-'); continue; }
  const text = board.stringForType('public.utf8-plain-text');
  if (!text.isNil()) say(ObjC.unwrap(text.dataUsingEncoding($.NSUTF8StringEncoding).base64EncodedStringWithOptions(0)));
}
"""

# wl-paste 每變一次就跑一次這段，內容在標準輸入。舊版不給 CLIPBOARD_STATE，所以另外問一次有哪些格式
WAYLAND_SCRIPT = ('if [ "$CLIPBOARD_STATE" = sensitive ] || "$0" --list-types 2>/dev/null | grep -qxF ' + HINT +
                  '; then echo -; else base64 | tr -d "\\n"; echo; fi')


def enabled():
    """這台電腦的開關，預設開。"""
    try:
        with open(SETTING, encoding="utf-8") as fh:
            return json.load(fh).get("on") is not False
    except (OSError, ValueError, AttributeError):
        return True


def set_enabled(on):
    if not isinstance(on, bool):
        raise ValueError(tr("開關只收開或關"))
    os.makedirs(os.path.dirname(SETTING), exist_ok=True)
    with open(SETTING + ".tmp", "w", encoding="utf-8") as fh:
        json.dump({"on": on}, fh)
    os.replace(SETTING + ".tmp", SETTING)
    return view()


def view():
    out = {"on": enabled()}
    if out["on"] and not sources():
        out["why"] = tr("這台電腦看不到剪貼簿：Wayland 要裝 wl-clipboard，X11 要裝 xclip，而且小幫手要在桌面環境裡執行")
    return out


def sources():
    """這台看剪貼簿的方法，照順序試：("lines", 指令) 是一直跑著的程式，("x11", xclip) 是每秒問一次。"""
    system = paths.system()
    if system == "darwin":
        return [("lines", ["/usr/bin/osascript", "-l", "JavaScript", "-e", MAC_SCRIPT])]
    if system in ("windows", "wsl"):
        exe = shutil.which("powershell.exe") or (clipboard.POWERSHELL if system == "wsl" else "powershell.exe")
        return [("lines", [exe, "-NoProfile", "-NonInteractive", "-STA", "-Command", WINDOWS_SCRIPT])]
    found = []
    if os.environ.get("WAYLAND_DISPLAY"):
        exe = paths.find_bin("wl-paste")
        if exe:
            found.append(("wayland", [exe, "--type", "text", "--watch", "sh", "-c", WAYLAND_SCRIPT, exe]))
    if os.environ.get("DISPLAY"):
        exe = paths.find_bin("xclip")          # xsel 問不到標記，會把密碼也送出去，所以只用 xclip
        if exe:
            found.append(("x11", [exe, "-selection", "clipboard", "-o"]))
    return found


def _x11_read(cmd):
    """回目前的文字；空的、不是文字、或標了機密回 None。"""
    def ask(target):
        got = subprocess.run([*cmd, "-t", target], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=5)
        return got.stdout if got.returncode == 0 else b""
    try:
        kinds = ask("TARGETS").decode("ascii", "replace").split()
        if HINT in kinds or "UTF8_STRING" not in kinds:
            return None
        return ask("UTF8_STRING").decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return None


class Watcher:
    def __init__(self, core=CORE):
        self.core = core
        self.proc = None
        self.running = None          # 這一輪的停止旗標；沒在看是 None
        self.last = ("", 0.0)
        self.echo = ("", 0.0)
        self.lock = threading.Lock()

    # ── 手機傳來的：寫進剪貼簿之前先記著，看到同一段就知道是自己寫的 ──

    def expect(self, text):
        with self.lock:
            self.echo = (_plain(text), time.monotonic() + ECHO)

    def written(self, copied):
        """寫入可能花了好幾秒，還沒看到的從寫完重新算；沒寫成就不等了。"""
        with self.lock:
            self.echo = (self.echo[0], time.monotonic() + ECHO if copied and self.echo[1] else 0.0)

    def _is_echo(self, text):
        with self.lock:
            mine, until = self.echo
            if text != mine or time.monotonic() > until:
                return False
            self.echo = ("", 0.0)     # 只認一次：之後在電腦上再複製同一段，照樣送
            return True

    # ── 看到一次變動 ──

    def seen(self, text):
        text = _plain(text)
        now = time.monotonic()
        if not text.strip() or len(text.encode("utf-8", "replace")) > MAX_BYTES or self._is_echo(text):
            return
        if text == self.last[0] and now - self.last[1] < SAME_COPY:
            return
        self.last = (text, now)
        try:
            self._core("POST", {"text": text})
        except (OSError, ValueError):
            pass                      # 核心沒開：這一段就不送，不留著補送，也不印出來

    def _core(self, method, body=None):
        from rooms.identity import USER
        req = urllib.request.Request(f"{self.core}/api/clipboard?as={USER}", method=method,
                                     data=json.dumps(body).encode() if body else None,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.load(resp)["result"]

    def wanted(self):
        try:
            return self._core("GET")["wanted"] is True
        except (OSError, ValueError, KeyError, TypeError):
            return self.running is not None         # 問不到（核心正在重啟）：維持原樣

    # ── 開始、停下 ──

    def follow(self):
        while True:
            self.step()
            time.sleep(ASK_EVERY)

    def step(self):
        want = enabled() and self.wanted()
        if want and self.running is None:
            self.running = threading.Event()
            threading.Thread(target=self._watch, args=(self.running,), daemon=True).start()
        elif not want and self.running is not None:
            self.stop()

    def stop(self):
        self.running.set()
        self.running = None
        proc = self.proc
        if proc:
            proc.kill()

    def _watch(self, stop):
        while not stop.is_set():
            for kind, cmd in sources():
                if stop.is_set():
                    return
                # 結束得很快就是這個方法在這台不能用（例如 GNOME 不給 wl-paste 看），換下一個
                (self._x11 if kind == "x11" else self._lines)(kind, cmd, stop)
            stop.wait(RETRY)

    def _lines(self, kind, cmd, stop):
        cwd = os.path.dirname(cmd[0]) or None if paths.system() in ("windows", "wsl") else None
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=cwd)
        except OSError:
            return
        self.proc = proc
        if stop.is_set():             # 剛好在開起來的時候被關掉
            proc.kill()
        start = time.monotonic()
        try:
            for line in proc.stdout:
                if stop.is_set():
                    break
                line = line.strip()
                if line in (b"", b"-", b"ready") or (kind == "wayland" and time.monotonic() - start < SETTLE):
                    continue
                try:
                    self.seen(base64.b64decode(line, validate=True).decode("utf-8", "replace"))
                except ValueError:
                    pass
        finally:
            proc.kill()
            proc.stdout.close()
            proc.wait()

    def _x11(self, _kind, cmd, stop):
        last = _x11_read(cmd)
        while not stop.wait(1):
            text = _x11_read(cmd)
            if text is not None and text != last:
                self.seen(text)
            last = text


def _plain(text):
    return text.replace("\r\n", "\n")


WATCHER = Watcher()


def background():
    threading.Thread(target=WATCHER.follow, daemon=True).start()


def write(text):
    """手機傳來的：寫進剪貼簿，並記著這段是自己寫的。Windows 上寫入時帶了標記，本來就不會被看到。"""
    if isinstance(text, str):
        WATCHER.expect(text)
    got = clipboard.write(text)
    WATCHER.written(got.get("copied") is True)
    return got
