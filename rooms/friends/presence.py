"""Only dispatch probes real windows. No background wake, fallback account or steer."""
from pathlib import Path
import time
import shlex

from . import turn, verify


def hooked(home, kind, event="PreToolUse"):
    """Reject a filtered, asynchronous, disabled or different installation's tool hook."""
    filename = "settings.json" if kind == "claude" else "hooks.json"
    try:
        data = turn.read(Path(home) / filename)
        if data.get("disableAllHooks"):
            return False
        expected = str(Path(__file__).resolve().parents[2] / "bin" / "room")
        return any(h.get("type") == "command" and set(h) <= {"type", "command", "timeout"}
                   and 5 <= h.get("timeout", 10) <= 600
                   and shlex.split(h.get("command", "")) == [expected, "hook"]
                   for group in data["hooks"][event]
                   if group.get("matcher", "") in ("", "*") and set(group) <= {"matcher", "hooks"}
                   for h in group["hooks"])
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def codex(dispatch, sid, verified_home):
    if not dispatch.window_open(sid):
        return "closed", None
    home = dispatch.codex_member(sid).get("home")
    for account in ([home] if home else dispatch.ACCOUNTS):
        if account not in dispatch.ACCOUNTS or Path(account) != verified_home or not hooked(account, "codex"):
            continue
        sock = dispatch._running_sock(account)
        if not sock:
            continue
        result, error = dispatch.adapter("cli", sock, {"method": "thread/state", "params": {"threadId": sid}})
        if not error:
            status = ((result or {}).get("threadRuntimeStatus") or {}).get("type")
            if status in ("idle", "active"):
                return ("idle" if status == "idle" else "busy"), sock
    return "closed", None


def deliver_codex(root, sid, sock, dispatch):
    job = turn.take(root, sid, "codex")
    if not job:
        return
    ticket, text = job
    guard = root / (sid + ".guard")
    # Sandbox overrides persist on this bridge. Use the verified all-tools hook
    # for this one turn. Do not silently change the owner's next sandbox.
    armed = turn.read(guard)
    result, error = dispatch.adapter("cli", sock, {"method": "turn/start", "params": {
        "threadId": sid, "input": [{"type": "text", "text": text}],
        "friendPeer": [armed["pid"], armed["start"]]}})
    tid = ((result or {}).get("turn") or {}).get("id")
    if not error and tid:
        with turn.locked(root, sid):
            current = turn.read(guard)
            if current["ticket"] != ticket:
                return
            turn.write(guard, dict(current, turn=tid))
        turn.write(root / (ticket + ".sent"), True)
    elif error in ("Thread is active; use turn/steer. No message sent.", "Thread is not ready; no message sent."):
        with turn.locked(root, sid):
            current = turn.read(guard)
            if current["ticket"] != ticket:
                return
            # A failed second delivery cannot unlock the previous friend turn.
            if current.get("prior_lock"):
                turn.write(guard, dict(current, ended=True))
            else:
                guard.unlink()
        turn.write(root / (ticket + ".sent"), False)
    # An ambiguous start stays locked. Never guess a turn by timestamp.


def probe(root, dispatch, sid, kind):
    guard = root / (sid + ".guard")
    if guard.exists() and not turn.ended(root, sid):
        with turn.locked(root, sid):
            if not guard.exists():
                return "busy"
            current = turn.read(guard)
            if current.get("ended"):
                return "busy"
        if current.get("kind") == "claude" and current.get("pid"):
            # Only the original interactive process could consume asyncRewake.
            # No timeout unlock. A dead/replaced process cannot resume this turn.
            pid = current["pid"]
            start = turn.procs.start_time(pid)
            if (start and start != current["start"]) or not turn.procs.alive(pid):
                turn.finish(root, sid, current["ticket"], "", confirmed=True)
        if current.get("kind") == "codex":
            if current.get("turn"):
                for end in dispatch.codex_turn_ends(sid):
                    if end["turn"] == current["turn"]:
                        turn.finish(root, sid, current["ticket"], "" if end["aborted"] else end["text"],
                                    confirmed=True)
                        return "busy"
            # If the event or turn/start reply was lost, only a terminal
            # record for this exact turn can release it. Discard any draft.
            home = dispatch.codex_member(sid).get("home")
            for account in ([home] if home else dispatch.ACCOUNTS):
                if account not in dispatch.ACCOUNTS or not (sock := dispatch._running_sock(account)):
                    continue
                result, error = dispatch.adapter("cli", sock, {"method": "friend/ended", "params": {
                    "threadId": sid, "turnId": current.get("turn", ""), "promptHash": current["prompt"]}})
                if not error and result and result.get("ended") is True:
                    turn.finish(root, sid, current["ticket"], "", confirmed=True)
                    break
        return "busy"
    if not turn.eligible(root, sid, kind):
        return "closed"
    home = Path(turn.coverage(root, sid, kind)["home"])
    if kind == "claude":
        live = dispatch.claude_live_homes().get(sid)
        if not live or home != Path(live) or not hooked(home, kind):
            return "closed"
        state = dispatch.claude_idle(sid)
        return "closed" if state is None or not dispatch.hook_waiting(sid) else "idle" if state else "busy"
    status, sock = codex(dispatch, sid, home)
    if status == "idle":
        deliver_codex(root, sid, sock, dispatch)
    return status


def report(root, dispatch, renew=None):
    epoch, sessions = turn.read(root / "watch")
    rows = {}
    if renew:
        for sid, kind in sessions.items():
            renew(root, sid, kind)
    # Removing a contact must not strand an in-flight guard after a core restart.
    watched = dict(sessions)
    for guard in root.glob("*.guard"):
        watched.setdefault(guard.stem, None)
    for sid, kind in watched.items():
        if turn.valid(sid):
            try:
                rows[sid] = [time.monotonic(), probe(root, dispatch, sid, kind)]
            except Exception:
                continue  # One lost window must not disable the other contacts.
    turn.write(root / "report", [epoch, rows])


def loop(directory, dispatch):
    renew = verify.Renewal()
    while True:
        try:
            report(Path(directory), dispatch, renew)
        except (OSError, ValueError):
            pass
        time.sleep(1)
