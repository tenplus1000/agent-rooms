"""Local enrolment for the Linux CLI builds exercised by friends_cli_check.

The owner enrols each conversation once. After that the local dispatcher may
renew it with the same checks. Neither the core, the relay nor a session hook
can enrol a window. The private turns directory is the local trust boundary.
"""
import argparse
import hashlib
import os
from pathlib import Path
import secrets
import socket
import struct
import subprocess
import sys
import time
import tomllib

from rooms import procs
from . import presence, turn

# Linux x86_64 executables, not the JS launcher or a self-reported version.
# Re-run both sides of the offline matrix before accepting a different build.
BUILDS = {
    "claude": "74c5538dddbdbacc701f55ada9b49f5b28790929678fcefe7e2e0c0331e48eb2",  # 2.1.355
    "codex": "fd1a66f8a2b9da897fab5da8918ed8fa34c821e16ab15c1ecf3dc82dce89d3f4",  # 0.178.0
}
REPO = Path(__file__).resolve().parents[2]
CODE = ("bin/room", "rooms/cli.py", "rooms/friends/turn.py")
RETRY = 15  # Hashing a CLI binary every second would be wasteful.


def require(condition):
    if not condition:
        raise ValueError("Unverified friend session")


def account(pid, kind):
    env = procs.environ(pid) or {}
    key = "CODEX_HOME" if kind == "codex" else "CLAUDE_CONFIG_DIR"
    return Path(env.get(key) or Path(env["HOME"]) / ("." + kind)).resolve(strict=True)


def identify(sid, kind, home):
    if kind == "claude":
        matches = []
        for path in (home / "sessions").glob("*.json"):
            info = turn.read(path)
            if info.get("sessionId") == sid and procs.alive(info.get("pid")):
                matches.append(info["pid"])
        pid, = matches
        return pid, None

    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(2)
        sock.connect(str(home / "app-server-control/app-server-control.sock"))
        pid, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        require(uid == os.getuid())
    window, = [p for p in procs.holding(sid) if p != pid and account(p, kind) == home]
    return pid, window


def process(pid, kind, home, *, certify):
    require(type(pid) is int and pid > 1 and account(pid, kind) == home)
    start = procs.start_time(pid)
    path = Path(f"/proc/{pid}/exe")
    info = path.stat()
    require(start and path.parent.stat().st_uid == os.getuid())
    if certify:
        args = procs.args(pid)
        require(args and "--dangerously-bypass-hook-trust" not in args)
        with path.open("rb") as stream:
            require(hashlib.file_digest(stream, "sha256").hexdigest() == BUILDS[kind])
        require(path.stat().st_ino == info.st_ino and start == procs.start_time(pid))
    # Including the inode catches exec() without a PID or start-time change.
    return dict(pid=pid, start=start, binary=[info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns])


def settings(home, kind):
    require(presence.hooked(home, kind) and presence.hooked(home, kind, "UserPromptSubmit"))
    files = [home / ("settings.json" if kind == "claude" else "hooks.json"),
             *(REPO / name for name in CODE)]
    if (REPO / "local.env").exists():
        files.append(REPO / "local.env")
    if kind == "codex":
        files.append(home / "config.toml")
        config = tomllib.loads(files[-1].read_text(encoding="utf-8"))
        # Server-side search cannot be intercepted by a local command hook.
        require(config.get("web_search") == "disabled" and config.get("features", {}).get("hooks") is True)
    return [hashlib.sha256(path.read_bytes()).hexdigest() for path in files]


def boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def snapshot(home, kind, pid, window, *, certify=False):
    result = process(pid, kind, home, certify=certify)
    if kind == "codex":
        result["window"] = process(window, kind, home, certify=certify)
    result.update(home=str(home), build=BUILDS[kind], config=settings(home, kind),
                  boot=boot_id())
    return result


def private(root):
    info = root.stat()
    require(root.is_absolute() and info.st_uid == os.getuid() and not info.st_mode & 0o077)


def committed():
    """Hashes of the hook code as committed, never a half-edited working file."""
    return [hashlib.sha256(subprocess.run(["git", "-C", str(REPO), "show", "HEAD:./" + name], check=True,
                                          capture_output=True, timeout=5).stdout).hexdigest() for name in CODE]


def continuous(old, new, restarted):
    """A renewal must not approve settings that the owner has not enrolled.

    The account's hook settings, local.env and Codex config must be unchanged.
    Our own hook code may change only through a commit followed by a restart.
    """
    if old == new:
        return True
    end = 1 + len(CODE)
    return (restarted and len(old) == len(new) and old[:1] + old[end:] == new[:1] + new[end:]
            and new[1:end] == committed())


def issue(root, sid, home, previous=None, restarted=False):
    require(procs.LINUX and turn.valid(sid) and home.is_absolute())
    private(root)
    home = home.resolve(strict=True)
    epoch, sessions = turn.read(root / "watch")
    kind = sessions[sid]
    require(kind in BUILDS)
    pid, window = identify(sid, kind, home)
    proof = snapshot(home, kind, pid, window, certify=True)
    proof.update(session=sid, kind=kind, epoch=epoch, nonce=secrets.token_hex(16))
    if previous is not None:
        require(previous["session"] == sid and previous["kind"] == kind and previous["home"] == str(home)
                and previous["nonce"] and continuous(previous["config"], proof["config"], restarted))
        if dict(previous, nonce="") == dict(proof, nonce=""):
            return  # A transient read failure. Keep the proof its hook already confirmed.
    # The next ordinary hook must still prove this particular instance is using
    # the configured command. An existing hook report cannot satisfy a reissue.
    turn.write(root / (sid + ".coverage"), proof)


def current(root, sid, kind):
    private(root)
    proof = turn.read(root / (sid + ".coverage"))
    epoch, sessions = turn.read(root / "watch")
    if (sessions.get(sid) != kind or proof["epoch"] != epoch or proof["kind"] != kind
            or proof["session"] != sid or not proof["nonce"]):
        return None
    live = snapshot(Path(proof["home"]), kind, proof["pid"], proof.get("window", {}).get("pid"))
    if all(proof[k] == value for k, value in live.items()):
        return proof
    return None


class Renewal:
    """Dispatcher only. Repeat enrolment for a conversation the owner enrolled before.

    This replaces typing the command, not any check in issue(). The next
    ordinary tool call must still confirm the new proof before mail is delivered.
    """
    def __init__(self):
        self.seen, self.tried, self.said = set(), {}, {}

    def __call__(self, root, sid, kind):
        path = root / (sid + ".coverage")
        if not path.exists():
            return  # Never enrolled, or withdrawn by the owner.
        try:
            if current(root, sid, kind):
                self.seen.add(sid)
                return
        except (ValueError, TypeError, KeyError, OSError, AttributeError):
            pass
        epoch = None
        try:
            epoch, _ = turn.read(root / "watch")
            last, at = self.tried.get(sid, (None, 0))
            if last == epoch and time.monotonic() - at < RETRY:
                return
            self.tried[sid] = epoch, time.monotonic()
            previous = turn.read(path)
            # Either the core or this dispatcher started since the last valid proof.
            restarted = previous["epoch"] != epoch or sid not in self.seen
            issue(root, sid, Path(previous["home"]), previous, restarted)
            self.say(sid, epoch, "Friend enrolment renewed, waiting for the next tool call")
        except Exception as error:  # Never stop reports for the other contacts.
            self.say(sid, epoch, f"Friend enrolment not renewed ({type(error).__name__}), mail stays in the inbox")

    def say(self, sid, epoch, text):
        if self.said.get(sid) != (epoch, text):
            self.said[sid] = epoch, text
            print(text, sid[:8], file=sys.stderr, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session")
    parser.add_argument("home", type=Path, help="Absolute Claude or Codex account directory")
    args = parser.parse_args()
    try:
        root = turn.local()
        require(root)
        issue(root, args.session, args.home)
    except (ValueError, TypeError, KeyError, OSError, AttributeError) as error:
        parser.error(f"Could not verify this window ({type(error).__name__}). Keep mail in the inbox.")
    print("Enrolled. Waiting for a fresh PreToolUse from this window.")


if __name__ == "__main__":
    main()
