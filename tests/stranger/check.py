"""陌生人第一次安裝：在全新的電腦（容器）裡，只拿公開版的內容，照 README 從頭裝到跟朋友互傳一封信。

  python3 -m tests.stranger.check                        檢查這個 repo 的 HEAD（自動去掉不公開的 docs/）
  python3 -m tests.stranger.check --repo R --rev C --drop "" --label 名字 --out 資料夾

全過結束碼 0，沒過 1。每次都留紀錄：<out>/<時間>-<label>/ 有 result.json、report.md、每一步的輸出和截圖，latest 指到最近一次。
設計、跟真的電腦差在哪：docs/clean-install-check.md。
"""
import argparse
import concurrent.futures
import datetime
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tests.stranger import readme  # noqa: E402

HERE = Path(__file__).resolve().parent
OUT = Path.home() / ".local/state/agent-rooms/clean-install"
KEEP = 30                    # 留最近幾次的紀錄（一次大約 2 MB）
RELAY = "relay.stranger.test"
HOME = "/home/alex"
# 陌生人連不到的地方：Tailscale 的網段和家裡的內網。這台主機本身另外用防火牆擋（主機走得到，容器預設也走得到）
PRIVATE = ("100.64.0.0/10", "10.0.0.0/8", "192.168.0.0/16")
# 整趟要跑的每一項。少一項、多一項、沒跑到，都不算過（verdict）
INSTALL = ("isolated", "readme", "links", "clone", "settings", "language", "core", "hooks", "hooks-again", "dispatch", "service")
BROWSER = ("page", "empty-map", "new-room", "folder", "new-talk", "hook-registers", "drag-in", "reply", "window-button",
           "friends-entry", "friends-no-key", "friends-join", "friends-letters", "friends-invite", "friends-away", "friends-told", "friends-reply",
           "friends-assistant", "friends-auto", "friends-busy", "friends-full", "no-errors")


class Broken(Exception):
    """這一步沒過，內容是寫給人看的原因。"""


def sh(*cmd, timeout=120, check=True, **more):
    done = subprocess.run([str(c) for c in cmd], stdin=None if "input" in more else subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, errors="replace", timeout=timeout, **more)
    if check and done.returncode:
        raise RuntimeError(f"{' '.join(map(str, cmd))[:200]}：{done.stdout.strip()[-800:]}")
    return done


def verdict(steps):
    """每一項都在、都過，才算過。"""
    return [s["id"] for s in steps] == list(INSTALL + BROWSER) and all(s["state"] == "pass" for s in steps)


def export(repo, rev, drop, folder):
    """公開版那一份變成一個只有一筆 commit 的 repo（folder/public.bundle），回它的 tree 編號。"""
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    tree = folder / "public"
    tree.mkdir()
    archive = subprocess.run(["git", "-C", str(repo), "archive", rev], capture_output=True, env=clean, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(tree, [m for m in tar if not any(m.name.startswith(d) or m.name == d.rstrip("/") for d in drop)], filter="tar")
    git = lambda *a: sh("git", "-C", tree, "-c", "user.name=check", "-c", "user.email=check@example.invalid",
                        "-c", "core.autocrlf=false", *a, env=clean).stdout.strip()
    git("init", "-q", "-b", "main")
    git("add", "-A", "-f")
    git("commit", "-q", "-m", "public")
    git("bundle", "create", folder / "public.bundle", "HEAD", "main")
    return git("rev-parse", "HEAD^{tree}")


def image(folder, name):
    """映像檔名帶內容的雜湊：Dockerfile 或替身改了就重建，沒改就沿用。裡面沒有任何 repo 的內容。"""
    files = sorted(p for p in folder.iterdir() if p.is_file())
    tag = f"agent-rooms-stranger-{name}:" + hashlib.sha256(b"".join(p.name.encode() + p.read_bytes() for p in files)).hexdigest()[:12]
    if sh("docker", "image", "inspect", tag, check=False).returncode:
        sh("docker", "build", "-q", "-t", tag, folder, timeout=900)
    return tag


class Check:
    def __init__(self, out, bundle, tree):
        self.out, self.bundle, self.tree = out, bundle, tree
        self.id = f"stranger-{os.getpid()}"
        self.box, self.browser, self.inviter = (f"{self.id}-{n}" for n in ("box", "browser", "inviter"))
        self.steps, self.skipped = [], []

    # ── 三台機器 ──
    def start(self):
        with concurrent.futures.ThreadPoolExecutor() as pool:
            clean, browser = pool.map(lambda n: image(HERE / n, n), ("box", "browser"))
        sh("docker", "network", "create", self.id)
        # 不用 --privileged（那會看得到主機的硬碟）：只給裡面那套 Docker 和 systemd 需要的
        sh("docker", "run", "-d", "--name", self.box, "--hostname", "stranger", "--network", self.id, "--cgroupns=private",
           "--cap-add", "SYS_ADMIN", "--cap-add", "NET_ADMIN", "--cap-add", "SYS_PTRACE", "--security-opt", "seccomp=unconfined", "--security-opt", "apparmor=unconfined",
           "--security-opt", "systempaths=unconfined", "--security-opt", "writable-cgroups=true",
           "--tmpfs", "/run", "--tmpfs", "/run/lock", "--tmpfs", "/tmp:exec", clean)
        sh("docker", "run", "-d", "--name", self.browser, "--network", f"container:{self.box}", browser, "sleep", "infinity")
        sh("docker", "run", "-d", "--name", self.inviter, "--network", self.id, "--network-alias", "inviter",
           "--network-alias", RELAY, browser, "sleep", "infinity")
        for name in (self.box, self.inviter):
            sh("docker", "cp", self.bundle, f"{name}:/srv/agent-rooms.git")
        sh("docker", "exec", self.inviter, "git", "clone", "-q", "/srv/agent-rooms.git", "/public")
        sh("docker", "cp", HERE / "inviter.py", f"{self.inviter}:/inviter.py")
        sh("docker", "exec", "-d", self.inviter, "sh", "-c", f"python -u /inviter.py /public {RELAY} >/inviter.log 2>&1")
        sh("docker", "exec", self.browser, "mkdir", "/shots")
        sh("docker", "cp", HERE / "browser.py", f"{self.browser}:/browser.py")
        self.wait(lambda: self.root("systemctl is-system-running", check=False).stdout.strip() in ("running", "degraded"), 60, "容器的 systemd 沒有起來")

    def sweep(self):
        """上一次被強制砍掉、來不及收的容器和網路（名字帶當時的程式編號，那個程式還在跑就不動）。"""
        for kind, field in (("container", "{{.Names}}"), ("network", "{{.Name}}")):
            command = ["docker", "ps", "-a"] if kind == "container" else ["docker", "network", "ls"]
            for name in sh(*command, "--format", field, check=False).stdout.split():
                owner = re.fullmatch(r"stranger-(\d+)(-(box|browser|inviter))?", name)
                if owner and not Path("/proc", owner[1]).exists():
                    sh("docker", kind, "rm", *(["-fv"] if kind == "container" else []), name, check=False)

    def stop(self):
        for name in (self.browser, self.inviter, self.box):
            sh("docker", "rm", "-fv", name, check=False)
        sh("docker", "network", "rm", self.id, check=False)

    def root(self, command, **more):
        """檢查程式自己要做的準備（不算陌生人的步驟）。"""
        return sh("docker", "exec", self.box, "sh", "-c", command, **more)

    def alex(self, script, timeout=300, folder="~/agent-rooms"):
        """陌生人在終端機貼上這幾行。走 su -l：跟真的登入一樣經過 PAM，systemctl --user 才認得他。任何一行失敗就停。"""
        text = f"cd {folder} || exit 1\nset -e -o pipefail\n{script}\n"
        self.root(f"printf %s {shlex.quote(text)} > /tmp/step.sh; chmod 644 /tmp/step.sh")
        return sh("docker", "exec", self.box, "su", "-l", "alex", "-c", "bash /tmp/step.sh", timeout=timeout, check=False)

    def wait(self, ready, seconds, why):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if ready():
                return
            time.sleep(.5)
        raise Broken(why() if callable(why) else why)

    # ── 一步一步 ──
    def step(self, name, title, run):
        if any(s["state"] != "pass" and s["id"] != "links" for s in self.steps):      # 連結壞了照樣裝得完，不擋後面
            self.steps.append(dict(id=name, title=title, state="unreached", detail="前面的步驟沒過，沒跑到"))
            return
        began, state = time.monotonic(), "pass"
        try:
            detail = run() or ""
        except (Broken, readme.Changed, RuntimeError, OSError, subprocess.TimeoutExpired) as error:
            state, detail = "fail", str(error)
        self.add(dict(id=name, title=title, state=state, detail=detail[-3000:], seconds=round(time.monotonic() - began, 1)))

    def add(self, row):
        self.steps.append(row)
        print(f"{'✓' if row['state'] == 'pass' else '✗' if row['state'] == 'fail' else '－'} {row['id']}：{row['title']}"
              + (f"（{row['seconds']} 秒）" if "seconds" in row else "") + ("" if row["state"] == "pass" else f"\n    {row['detail']}"), flush=True)

    def run_block(self, name, code, sees=(), timeout=300):
        done = self.alex(code, timeout, "~" if code.startswith("git clone") else "~/agent-rooms")
        (self.out / f"{name}.log").write_text(f"$ {code}\n{done.stdout}\n[結束碼 {done.returncode}]\n", encoding="utf-8")
        if done.returncode:
            raise Broken(f"照 README 打的指令失敗（結束碼 {done.returncode}）：\n{done.stdout.strip()[-1500:]}")
        for words in sees:
            if words not in done.stdout:
                raise Broken(f"README 說會看到「{words}」，實際是：\n{done.stdout.strip()[-1500:]}")
        return done.stdout.strip()[-600:]

    def isolated(self):
        """先把陌生人連不到的地方擋掉，再確認真的連不到、真的沒有主機的東西。"""
        gateway = self.root("ip route show default").stdout.split()[2]
        self.root("; ".join([f"ip route add blackhole {net}" for net in PRIVATE])
                  + f"; iptables -t raw -I PREROUTING -d {gateway} -j DROP; iptables -I OUTPUT -d {gateway} -j DROP")
        # 容器共用主機的核心。主機是 WSL 時 /proc/version 會讓房間以為這台是 WSL，換成一般 Linux 的寫法
        self.root("echo 'Linux version 6.8.0-generic (stand-in) #1 SMP' > /etc/plain-version && mount --bind /etc/plain-version /proc/version")
        # 每個帳號「都要先開過一次」（README 第 1 步）：登入過、開過會留下的檔，鑰匙是假的。
        # 額度查詢會拿鑰匙去問廠商，假的不送出去：那幾個網址在這台一律指回自己
        login = dict(claudeAiOauth=dict(accessToken="stand-in", refreshToken="stand-in", expiresAt=4102444800000, scopes=[], subscriptionType="max"))
        files = {".claude/settings.json": "{}", ".claude/.credentials.json": json.dumps(login), ".codex/config.toml": 'model = "stand-in"\n',
                 ".codex/auth.json": json.dumps(dict(tokens=dict(access_token="stand-in", refresh_token="stand-in")))}
        self.root("for h in api.anthropic.com console.anthropic.com platform.claude.com claude.ai chatgpt.com api.openai.com auth.openai.com; "
                  "do echo 127.0.0.1 $h; done >> /etc/hosts; " + "; ".join(
                      f"install -D -o alex -g alex -m 600 /dev/null {HOME}/{name}; printf %s {shlex.quote(text)} > {HOME}/{name}" for name, text in files.items())
                  + f"; chown -R alex:alex {HOME}/.claude {HOME}/.codex")
        mounts = json.loads(sh("docker", "inspect", "-f", "{{json .Mounts}}", self.box).stdout)
        if [m for m in mounts if m["Type"] != "volume" or m["Destination"] not in ("/var/lib/docker", "/var/lib/containerd")]:
            raise Broken(f"容器掛了主機的資料夾：{mounts}")
        if self.root("command -v tailscale || ip link show tailscale0", check=False).returncode == 0:
            raise Broken("容器裡有 Tailscale")
        if self.root("test -d ~alex/agent-rooms || env | grep -q ^ROOMS_", check=False).returncode == 0:
            raise Broken("容器裡已經有房間工具的東西")
        for address in ("100.100.100.100:80", f"{gateway}:8775", f"{gateway}:22"):
            host, port = address.split(":")
            if self.root(f"timeout 2 bash -c 'exec 3<>/dev/tcp/{host}/{port}'", check=False).returncode == 0:
                raise Broken(f"連得到 {address}，不夠乾淨")
        return f"沒有主機的資料夾、沒有 Tailscale，連不到 {'、'.join(PRIVATE)} 和主機 {gateway}"

    def core_up(self, code):
        said = self.run_block("core", code, timeout=600)
        shown = lambda: self.alex("docker compose ps; curl -s http://127.0.0.1:8775/api/overview").stdout
        self.wait(lambda: "healthy" in shown().replace("unhealthy", ""), 90,
                  lambda: "`docker compose ps` 一直沒有 healthy：\n" + self.alex("docker compose ps -a; docker compose logs --tail 40").stdout[-1500:])
        if '{"ok": true' not in shown():
            raise Broken(f"/api/overview 不是 README 寫的樣子：{shown()[-600:]}")
        # 測試中繼的憑證是自簽的，加進核心的信任清單。先確認清單本來就有公開憑證，不然真的中繼也連不上
        where = "python -c 'import ssl; print(ssl.get_default_verify_paths().cafile or \"\")'"
        self.wait(lambda: sh("docker", "exec", self.inviter, "test", "-s", "/inviter/cert.pem", check=False).returncode == 0, 20,
                  lambda: "邀請人那台沒有起來：" + sh("docker", "exec", self.inviter, "cat", "/inviter.log").stdout[-800:])
        cert = sh("docker", "exec", self.inviter, "cat", "/inviter/cert.pem").stdout
        core = f"cd {HOME}/agent-rooms && docker compose exec -T -u 0 rooms sh -c "
        trust = self.root(core + shlex.quote(f"f=$({where}); grep -c BEGIN \"$f\"; printf %s {shlex.quote(cert)} >> \"$f\"")).stdout
        if int(trust.split()[0]) < 50:
            raise Broken("核心的容器裡沒有公開憑證，連不上任何 https 中繼")
        return said

    def foreground(self, code):
        """在前景跑一下，看到 README 寫的那行，再按 Ctrl+C。"""
        promised = "本機小幫手跟著開了，127.0.0.1: 8777"
        done = self.alex(f"timeout --preserve-status -s INT 12 {code} || true", 60)
        (self.out / "dispatch.log").write_text(done.stdout, encoding="utf-8")
        if promised not in done.stdout:
            raise Broken(f"README 說會看到「{promised}」，實際是：\n{done.stdout.strip()[-1500:]}")
        return promised

    def service(self, code):
        self.run_block("service", code)
        shown = lambda: self.alex("systemctl --user --no-pager status rooms-dispatch || true; echo; tail -n 20 data/dispatch.log; ss -ltn | grep -q :8777 && echo helper-listening").stdout
        self.wait(lambda: "active (running)" in shown() and "helper-listening" in shown(), 30,
                  lambda: f"轉送程式或本機小幫手沒有起來：\n{shown()[-1500:]}")
        return "active (running)，小幫手在 8777"

    def install(self):
        self.step("isolated", "全新的電腦，沒有主機的任何東西", self.isolated)
        public = self.bundle.parent / "public"
        plan = []

        def read():
            plan.extend(readme.plan((public / "README.zh-TW.md").read_text(encoding="utf-8")))
            self.skipped = [dict(step=p["step"], code=p["code"].splitlines()[0], why=p["why"]) for p in plan if p["how"] == "skip"]
        self.step("readme", "README 的安裝步驟跟檢查對得上", read)

        def links():
            pages = sorted(p for p in public.rglob("*.md") if ".git" not in p.parts)
            bad = {str(p.relative_to(public)): got for p in pages
                   if (got := readme.broken_links(p.read_text(encoding="utf-8"), lambda to, p=p: (p.parent / to).exists()))}
            if bad:
                raise Broken("公開版沒有這些檔，陌生人點下去是 404：" + "；".join(f"{n} → {'、'.join(to)}" for n, to in bad.items()))
        self.step("links", "說明文件連到的檔，公開版都有", links)
        code = iter([p["code"] for p in plan if p["how"] != "skip"] or [""] * 7)
        clone, env, language, core, hooks, dispatch, service = code
        self.step("clone", "2. 取得程式", lambda: self.run_block("clone", clone.replace(readme.CLONE_URL, "/srv/agent-rooms.git")))
        self.step("settings", "3. 建 local.env", lambda: self.run_block("settings", f"cat > local.env <<'EOF'\n{env}\nEOF"))
        self.step("language", "3. 選語言", lambda: self.run_block("language", language, ["語言：中文，寫進"]))
        self.step("core", "3. 核心起來", lambda: self.core_up(core))
        self.step("hooks", "4. 接上本機的 coding agent", lambda: self.run_block(
            "hooks", hooks, ["加了 UserPromptSubmit、PostToolUse", "加了房間工具（MCP）"]))
        self.step("hooks-again", "4. 再跑一次不重複加", lambda: self.run_block("hooks-again", hooks, ["房間 hook 都已經在了", "房間工具已經在了"]))
        self.step("dispatch", "5. 在前景跑轉送程式", lambda: self.foreground(dispatch))
        self.step("service", "5. 設開機自動啟動", lambda: self.service(service))

    def browse(self):
        """8、9. 打開頁面，走完第一次使用的清單。"""
        if any(s["state"] != "pass" and s["id"] != "links" for s in self.steps):
            for name in BROWSER:
                self.steps.append(dict(id=name, title=f"第一次使用清單：{name}", state="unreached", detail="沒裝起來，沒跑到"))
            return
        talk = subprocess.Popen(["docker", "exec", "-i", self.browser, "python", "-u", "/browser.py"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=(self.out / "browser.err").open("w"), text=True)
        for line in talk.stdout:
            row = json.loads(line)
            if "ask" in row:
                done = self.alex(row["ask"], 120) if row.get("on") != "inviter" else sh(
                    "docker", "exec", "-e", "ROOMS_USER_ID=ann", "-w", "/public", self.inviter, "sh", "-c", row["ask"], check=False)
                talk.stdin.write(json.dumps(dict(out=done.stdout, code=done.returncode)) + "\n")
                talk.stdin.flush()
            else:
                self.add(dict(id=row.pop("step"), **row))
        talk.wait()
        sh("docker", "cp", f"{self.browser}:/shots/.", self.out, check=False)

    def logs(self):
        keep = {"core-container.log": "cd ~alex/agent-rooms && docker compose logs --no-color", "dispatch-service.log": "cat ~alex/agent-rooms/data/dispatch.log",
                "claude.log": "cat ~alex/stand-in-claude.log ~alex/terminal.log", "hooks.json": "cat ~alex/.claude/settings.json"}
        for name, command in keep.items():
            (self.out / name).write_text(self.root(command, check=False).stdout, encoding="utf-8")
        (self.out / "inviter.log").write_text(sh("docker", "exec", self.inviter, "cat", "/inviter.log", check=False).stdout, encoding="utf-8")


def report(result):
    mark = {"pass": "過", "fail": "**沒過**", "unreached": "沒跑到"}
    lines = [f"# 乾淨安裝檢查：{'通過' if result['passed'] else '沒過'}", "",
             f"- 版本：{result['label']}（公開版內容 {result['tree'][:12]}）", f"- 時間：{result['at']}，{result['seconds']} 秒", ""]
    if result.get("error"):
        lines += [f"檢查本身中斷：{result['error']}", ""]
    lines += ["| 步驟 | 結果 | 截圖 |", "|---|---|---|"]
    lines += [f"| {s['title']} | {mark[s['state']]} | {'[圖](' + s['shot'] + ')' if s.get('shot') else ''} |" for s in result["steps"]]
    lines += ["", *(f"## {s['title']}\n\n```\n{s['detail']}\n```\n" for s in result["steps"] if s["state"] == "fail")]
    lines += ["## README 裡這次沒跑的步驟", "", *(f"- 第 {s['step']} 步 `{s['code']}`：{s['why']}" for s in result["skipped"])]
    return "\n".join(lines) + "\n"


def summary(result):
    """一行：給 commit 的人和房間看。"""
    bad = [s for s in result["steps"] if s["state"] == "fail"]
    if result["passed"]:
        return f"乾淨安裝檢查通過（{len(result['steps'])} 項，{result['seconds']} 秒）"
    why = result.get("error") or "；".join(f"{s['title']}：{' '.join(s['detail'].split())[:300]}" for s in bad)
    return f"乾淨安裝檢查沒過：{why}"


def write_atomic(path, text):
    path.with_suffix(".new").write_text(text, encoding="utf-8")
    path.with_suffix(".new").replace(path)


def main():
    parse = argparse.ArgumentParser(description="陌生人第一次安裝的檢查")
    parse.add_argument("--repo", default=str(HERE.parents[1]))
    parse.add_argument("--rev", default="HEAD")
    parse.add_argument("--drop", default="docs/", help="不公開的資料夾，逗號分隔")
    parse.add_argument("--label", default="", help="紀錄上寫的版本（預設用 --rev 的短編號）")
    parse.add_argument("--out", type=Path, default=OUT)
    parse.add_argument("--result", type=Path, help="結果另外寫一份到這個檔（發布流程讀它）")
    args = parse.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit("被中斷"))      # 走 finally：收掉容器、照樣留下「沒過」的紀錄
    began, now = time.monotonic(), datetime.datetime.now().astimezone()
    label = args.label or sh("git", "-C", args.repo, "rev-parse", "--short", args.rev).stdout.strip()
    out = args.out / (f"{now:%Y%m%d-%H%M%S}-" + re.sub(r"[^\w.-]", "_", label))
    out.mkdir(parents=True)
    result = dict(label=label, at=now.isoformat(timespec="seconds"), tree="", passed=False, steps=[], skipped=[], folder=str(out),
                  error="檢查沒有跑完")
    with tempfile.TemporaryDirectory() as folder:
        folder, check = Path(folder), None
        try:
            result["tree"] = export(args.repo, args.rev, [d for d in args.drop.split(",") if d], folder)
            check = Check(out, folder / "public.bundle", result["tree"])
            result["steps"], result["skipped"] = check.steps, check.skipped
            check.sweep()
            check.start()
            check.install()
            result["skipped"] = check.skipped
            check.browse()
            check.logs()
            result["passed"] = verdict(check.steps)
            del result["error"]
        except Exception as error:           # 檢查自己壞了也是沒過：不能因為沒跑完就放行
            result["error"] = f"{type(error).__name__}: {error}"[:1500]
        finally:
            if check:
                check.stop()
            result["seconds"] = round(time.monotonic() - began)
            result["summary"] = summary(result)
            write_atomic(out / "result.json", json.dumps(result, ensure_ascii=False, indent=1))
            write_atomic(out / "report.md", report(result))
            if args.result:
                write_atomic(args.result, json.dumps(result, ensure_ascii=False))
            link = args.out / "latest.new"
            link.unlink(missing_ok=True)
            link.symlink_to(out.name)
            link.replace(args.out / "latest")
            for old in sorted(p for p in args.out.iterdir() if re.match(r"\d{8}-\d{6}-", p.name) and p.is_dir())[:-KEEP]:
                shutil.rmtree(old, ignore_errors=True)
    print(f"\n{result['summary']}\n紀錄：{out}/report.md")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
