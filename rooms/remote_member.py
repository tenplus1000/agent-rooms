"""叫醒程式：成員住在別台機器（例如一直開著的雲端主機），由這支在那台替它聽核心、有事就跑一輪。

一個成員可以同時接好幾套核心（例如筆電一套、雲端一套），每套開一個子程序各自長輪詢，互不影響：一套關機，另一套照常。
有人找它就用 `claude -p --resume` 接著同一個對話跑一輪（同 dispatch 的背景成員，隔離開法），兩套合起來一次只跑一輪。
那一輪的環境變數指著叫醒它的那套，所以 room 指令和 hook 都回到那套；要用另一套寫 `room --core <名字>`。

用法：rooms-remote-member <設定檔.json>　　設定檔和安裝見 docs/remote-member.md
"""
import argparse
import contextlib
import fcntl
import glob
import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid

from rooms import dispatch, isolate, perms, procs, remote
from rooms.dispatch import Refused, call, log
from rooms.i18n import tr
from rooms.identity import REOPEN_MARK, USER, USER_NAME

BUDGET = 40_000            # 全域角色一輪開頭最多幾個字（直接當訊息送，沒有 hook 內容的 1 萬字上限）
OTHER_BUDGET = 8_000       # 另一套核心的各房間現況最多幾個字
OTHER_WAIT = 15            # 另一套核心等幾秒沒回就當它關著
RETRY = (5, 10, 20, 40, 60)     # 核心連不上：隔幾秒再試，最後一直每 60 秒
CUTS = 3                   # 同一批跑到一半被中斷（主機重開）最多重來幾次


def load(path):
    path = os.path.abspath(os.path.expanduser(path))
    with open(path, encoding="utf-8") as fh:
        conf = json.load(fh)
    missing = [k for k in ("identity", "cores", "cwd") if not conf.get(k)]
    if missing:
        raise SystemExit(tr("{0} 少了：{1}", path, tr("、").join(missing)))
    if not os.path.isdir(conf["cwd"]):
        raise SystemExit(tr("沒有這個資料夾：{0}", conf["cwd"]))
    os.makedirs(remote.state_dir(conf), mode=0o700, exist_ok=True)
    return path, conf


def conversation(conf):
    """它的對話 id：設定寫了就用，沒寫就第一次自己產生、記在 state。"""
    if conf.get("conversation"):
        return conf["conversation"]
    path = os.path.join(remote.state_dir(conf), "conversation")
    with contextlib.suppress(FileExistsError), open(path, "x", encoding="utf-8") as fh:
        fh.write(str(uuid.uuid4()))
    with open(path, encoding="utf-8") as fh:
        return fh.read().strip()


class RemoteWorker(dispatch.HeadlessClaudeWorker):
    def __init__(self, conf, core):
        super().__init__(conf["identity"])
        self.conf, self.core, self.folder = conf, core, remote.state_dir(conf)
        self.convo = conversation(conf)
        self.home = os.path.expanduser(conf.get("home") or "~/.claude")
        self.seen = {}
        self.turn_log = os.path.join(self.folder, f"turn-{core}.jsonl")
        self.batch, self.answered_to, self.tries, self.kept = [], 0, 0, False

    # ── 檔案：處理到一半的那批、還沒送到的回答 ──

    def _file(self, kind):
        return os.path.join(self.folder, f"{kind}-{self.core}.json")

    def _read(self, kind):
        try:
            with open(self._file(kind), encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    def _write(self, kind, value):
        path = self._file(kind)
        if value is None:
            with contextlib.suppress(FileNotFoundError):
                os.remove(path)
            return
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(value, fh, ensure_ascii=False)
        os.replace(path + ".tmp", path)

    # ── 監聽 ──

    def run(self):
        fails = 0
        while not self.stop:
            try:
                self.send_kept()
                left = self._read("batch")
                if not left:
                    got = self.listen(self.conf.get("wait", 30))
                    if fails:
                        log(self.core, tr("核心接回來了"))
                    fails = 0
                    if not got["events"]:
                        continue
                if self.stop or self.out_of_quota(self.member()["account"]):
                    continue
                with self.my_turn() as mine:
                    if mine:
                        self.one(left)
            except Exception as error:              # noqa: BLE001  一套出錯不能停；下一圈再試
                if not fails:
                    log(self.core, tr("連不上或出錯，會一直重試"), repr(error)[:300])
                self.sleep(RETRY[min(fails, len(RETRY) - 1)])
                fails += 1

    def listen(self, wait):
        got = call("GET", "/api/listen", session=self.session, wait=wait, triggers_only=1, consume=0)
        return dict(got, events=[remote.plain(e) for e in got["events"]])

    def sleep(self, seconds):
        until = time.time() + seconds
        while not self.stop and time.time() < until:
            time.sleep(min(1, max(0, until - time.time())))

    @contextlib.contextmanager
    def my_turn(self):
        """好幾套核心合起來一次只跑一輪：拿到才回 True。上一個叫醒程式留下、還在跑的那一輪也要等。"""
        with open(os.path.join(self.folder, "turn.lock"), "w") as fh:
            touched = time.time()
            while not self.stop:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if not self.running():
                        break
                    fcntl.flock(fh, fcntl.LOCK_UN)
                except BlockingIOError:
                    pass
                if time.time() - touched > 30:
                    touched = time.time()
                    self.touch()
                time.sleep(1)
            yield not self.stop

    def running(self):
        for path in glob.glob(os.path.join(self.folder, "running", "*.pid")):
            try:
                with open(path) as fh:
                    pid = int(fh.read().strip() or 0)
            except (OSError, ValueError):
                continue
            if pid and any(self.convo in a for a in procs.args(pid) or ()):
                return True
            with contextlib.suppress(OSError):
                os.remove(path)
        return False

    def one(self, left):
        """拿到輪次了：跑上次留下的那批，或現在在等的那批。"""
        if left:
            if left["cuts"] >= CUTS:
                self._write("batch", None)
                self.fail("failed_after", tr("這一批跑到一半被中斷 {0} 次，不再重試；要的話再找它一次", CUTS), left["events"])
                return
            self.tries = left["cuts"]
            return self.turn(left["room_id"], left["events"])
        got = self.listen(0)                        # 等輪次的時候可能又來了幾則，一起處理
        if not got["events"]:
            return
        room_id, events = dispatch.batch_of(got)
        self.sent = [t for t in self.sent if time.time() - t < 3600]
        if len(self.sent) >= dispatch.CAP_PER_HOUR and not dispatch.is_dm(events):
            self.note("capped", tr("一小時內已叫醒 {0} 次，先停；訊息留著", dispatch.CAP_PER_HOUR), light=True)
            self.sleep(60)
            return
        self.tries = 0
        self.turn(room_id, events)

    # ── 一輪 ──

    def member(self):
        return {"account": self.conf.get("account") or "claude", "home": self.home, "cwd": self.conf["cwd"], "mode": self.conf.get("mode") or "auto",
                "model": self.conf.get("model"), "effort": self.conf.get("effort"), "conversation": self.convo,
                "started": bool(glob.glob(os.path.join(self.home, "projects", "*", self.convo + ".jsonl"))), **self.seen}

    def save_member(self, member):
        self.seen = {k: member[k] for k in ("is_56", "is_56_model", "blocked_streak") if k in member}

    def copy_ready(self, events):
        return True

    def turn(self, room_id, events, prompt=None):
        self.batch, self.answered_to, self.kept = list(events), 0, False
        self.batch_room = room_id
        with contextlib.suppress(FileNotFoundError):
            os.remove(self.turn_log)
        super().turn(room_id, events, prompt)
        if not self.kept:
            self._write("batch", None)

    def compose(self, room_id, events):
        from rooms import cli
        overview = call("GET", "/api/overview")
        missing = remote.fetch(events, cli.fetch_file)
        notes = [tr("（這一批上次處理到一半被中斷了：先看做到哪，已經做過的不要重做。）")] if self.tries else []
        notes += [tr("（附件 {0} 沒有抓到這台：{1}）", rel, why) for rel, why in missing]
        notes.append(self.core_note())
        is_global = self.session in (overview.get("globals") or {})
        names = cli.room_names(overview)
        lines = [cli.line_for(e, names, self.session) for e in events]
        if dispatch.is_dm(events):
            text = dispatch.render_dm(events, cli.notice_lines(overview)) + "\n\n" + "\n".join(notes)
            if is_global and not self.member()["started"]:      # 對話的第一輪：之後的私訊不再重複給規則
                text += "\n\n" + cli.global_text(self.session, overview, [], budget=BUDGET)
            return text
        if not is_global:
            body = dispatch.render_claude(call("GET", f"/api/rooms/{room_id}", **{"as": self.session}), self.session, events)
            return tr(REOPEN_MARK) + "\n".join(notes) + "\n\n" + body
        parts = [tr(REOPEN_MARK) + "\n".join(notes), cli.global_text(self.session, overview, lines, budget=BUDGET),
                 tr("- 你在背景跑、沒有視窗：回話一律用上面的 say 指令，直接寫在這裡的文字沒有人看得到。")]
        return "\n\n".join(parts + self.other_cores())

    def core_note(self):
        room_cmd = os.path.join(dispatch.ROOT, "bin", "room")
        others = [n for n in self.conf["cores"] if n != self.core]
        text = tr("（這一輪是「{0}」那套房間叫醒你的，`{1} <指令> --session {2}` 不寫 --core 就送到這套。", self.core, room_cmd, self.session)
        if others:
            text += tr("另外接著：{0}，要用它就在指令加 `--core <名字>`；兩套各有各的房號。", tr("、").join(tr("「{0}」", n) for n in others))
        return text + tr("你跟那些房間不在同一台機器，開成員（spawn）要加 `--quote \"<{0} 叫你開的原話>\"`。）", USER_NAME)

    def other_cores(self):
        """另外幾套核心的各房間現況。關著的寫明連不到，不擋這一輪。"""
        from rooms import cli
        found = []
        for name in self.conf["cores"]:
            if name == self.core:
                continue
            try:
                got = subprocess.run([os.path.join(dispatch.ROOT, "bin", "room"), "overview", "--core", name], timeout=OTHER_WAIT,
                                     stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True).stdout
                found.append(tr("「{0}」那套的", name) + cli.summary_of(json.loads(got), OTHER_BUDGET))
            except (OSError, ValueError, KeyError, subprocess.SubprocessError):
                found.append(tr("「{0}」那套現在連不到（可能關機了）：要在那邊做的先記下來，等它回來再送。", name))
        return found

    def launch(self, member, is_56):
        try:
            held = remote.perms(call("GET", "/api/perms", session=self.session))
        except Exception:                           # noqa: BLE001
            held = remote.perms(None)
        args = [self.conf.get("claude") or dispatch.CLAUDE_BIN, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                "--allowedTools", f"Bash({os.path.join(dispatch.ROOT, 'bin', 'room')}:*)", *(self.conf.get("allow") or ()),
                "--permission-mode", member["mode"]]
        env = dict(os.environ, **{k: str(v) for k, v in (self.conf.get("env") or {}).items()})
        if self.conf.get("isolated", True):
            args += isolate.args(member["cwd"])
            env.update(isolate.ENV)
        if is_56:
            args += ["--settings", self.NO_MODEL_SWITCH]
        args += ["--resume" if member["started"] else "--session-id", self.convo]
        for flag in ("model", "effort"):
            if member.get(flag):
                args += ["--" + flag, member[flag]]
        if held.get("perms") is not None and not held["perms"].get("edit"):
            args += ["--disallowedTools", " ".join(sorted(perms.EDIT_TOOLS))]      # shell 寫檔由 PreToolUse hook 擋
        env.update(ROOMS_DISPATCHED="1", ROOMS_TURN_LOG=self.turn_log)
        env.pop("CLAUDE_CONFIG_DIR", None)
        if os.path.realpath(self.home) != os.path.realpath(os.path.expanduser("~/.claude")):
            env["CLAUDE_CONFIG_DIR"] = self.home
        if self.conf.get("token_file"):
            with open(os.path.expanduser(self.conf["token_file"]), encoding="utf-8") as fh:
                env["CLAUDE_CODE_OAUTH_TOKEN"] = fh.read().strip()
        # 先記下這一批再開：主機中途重開，下次啟動才知道有一批做到一半
        self._write("batch", {"room_id": self.batch_room, "events": self.batch, "cuts": self.tries + 1})
        proc = subprocess.Popen(args, cwd=member["cwd"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)
        os.makedirs(os.path.join(self.folder, "running"), exist_ok=True)
        with open(os.path.join(self.folder, "running", self.core + ".pid"), "w") as fh:
            fh.write(str(proc.pid))
        return proc

    def put_back(self, room_id, events):
        """撞到額度：整批留在這台，重置後再跑。核心那邊的游標不倒回（一般成員從遠端倒不了）。"""
        self.kept = True
        self._write("batch", {"room_id": room_id, "events": events, "cuts": self.tries})

    def watch_now(self, run, asked):
        while not run.ended.wait(30):
            self.touch()                            # 在做事時沒有在聽：替它記心跳，畫面才不會變成不在線上

    def asked_during(self, asked):
        try:
            with open(self.turn_log, encoding="utf-8") as fh:
                return [json.loads(line) for line in fh if line.strip()]
        except (OSError, ValueError):
            return []

    # ── 回答私訊 ──

    def dm_done(self, text, why="", parts=None, turn="", ended=None, final=True):
        """這一輪回答了使用者的私訊就貼回私訊那間；沒有私訊在等就不貼。回有沒有貼。"""
        asks = [e for e in self.batch + self.asked_during(()) if e.get("dm") and e.get("from") == USER]
        text = (text or why).strip()
        if not asks or not text:
            return False
        room_id, last = asks[-1]["room_id"], asks[-1]["seq"]
        again, self.answered_to = self.answered_to >= last, last
        self.answer({"room_id": room_id, "text": text, "seq": last, "again": again})
        return True

    def answer(self, one):
        for wait in (0, 2, 5, 10):
            time.sleep(wait)
            try:
                return self.post_answer(one)
            except Refused as error:
                return log(self.core, tr("私訊的回答核心不收"), error)
            except Exception as error:              # noqa: BLE001
                log(self.core, tr("交私訊的回答失敗"), repr(error)[:200])
        self._write("answers", (self._read("answers") or []) + [one])       # 核心剛好關了：留著，接回來再送

    def post_answer(self, one):
        """第一次不指明回哪一則，前面送到的都算回了；同一輪之後補的要指明，不然會被當成自己開口。"""
        path = f"/api/rooms/{one['room_id']}/post"
        if not one["again"]:
            try:
                return call("POST", path, text=one["text"])
            except Refused:
                pass
        return call("POST", path, text=one["text"], reply_to=one["seq"])

    def send_kept(self):
        while waiting := self._read("answers"):
            try:
                self.post_answer(waiting[0])
            except Refused as error:
                log(self.core, tr("私訊的回答核心不收"), error)
            self._write("answers", waiting[1:] or None)


# ── 程式本身 ─────────────────────────────────────

def child(conf, core):
    worker = RemoteWorker(conf, core)
    parent = os.getppid()

    def stop(*_):
        worker.stop = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    def orphan():
        while os.getppid() == parent:
            time.sleep(5)
        worker.stop = True
    threading.Thread(target=orphan, daemon=True).start()
    log(core, tr("開始替 {0} 監聽 {1}", conf["identity"], os.environ["ROOMS_URL"]))
    worker.run()            # 在主執行緒跑：做完手上那一輪才結束


def main(argv=None):
    p = argparse.ArgumentParser(prog="rooms-remote-member", description=tr("替住在這台的成員聽一套或好幾套核心，有事就叫醒它"))
    p.add_argument("config")
    p.add_argument("--core", help=argparse.SUPPRESS)      # 內部用：子程序各聽一套
    a = p.parse_args(argv)
    path, conf = load(a.config)
    if a.core:
        return child(conf, a.core)
    conversation(conf)
    stopping, kids = threading.Event(), {}

    def stop(*_):
        stopping.set()
        for proc in kids.values():
            if proc.poll() is None:
                proc.terminate()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while not stopping.is_set():
        for name in conf["cores"]:
            if name not in kids or kids[name].poll() is not None:
                if name in kids:
                    log(name, tr("子程序停了（{0}），重新開", kids[name].returncode))
                env = {**os.environ, **remote.core_env(conf, name), "ROOMS_CORES": path}
                os.makedirs(env["ROOMS_DATA_DIR"], mode=0o700, exist_ok=True)
                kids[name] = subprocess.Popen([sys.executable, "-P", "-m", "rooms.remote_member", path, "--core", name], env=env)
        stopping.wait(5)
    for proc in kids.values():
        if proc.poll() is None:
            proc.terminate()        # 訊號來的時候剛好在開新的：再講一次
    for proc in kids.values():
        proc.wait()         # 正在跑的那一輪做完、回答送出去才走


if __name__ == "__main__":
    main()
