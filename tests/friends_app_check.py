"""Run under /tmp/agent-rooms-uicheck.lock. Two real owner pages, one disposable loopback relay."""
from contextlib import ExitStack
from pathlib import Path
import json
import os
import threading
import subprocess
import sys

from rooms import server
from rooms.core import Core, USER
from rooms.friends import lab, relay, service
from rooms.friends.inbox import Inbox
from tests.friends_tmp import temporary_store


def check():
    with ExitStack() as stack:
        root = Path(stack.enter_context(temporary_store()))
        key = relay.token()
        port = stack.enter_context(lab.serving(relay.server(relay.Queue(root / "queue.db"), registration=key)))
        endpoints = []
        stop = threading.Event()
        for n, (width, name, agent) in enumerate(((1400, "小安", "管家"), (412, "小林", "維修"))):
            core = Core(root / str(n))
            core.register("assistant", "claude", agent)
            box = core.friends = Inbox(core, name, relay.Client(port, registration=None if n else key), {})
            box.invite_base = "agentrooms://friends/"
            box.on_letter = core.friend_notification
            box.request("settings", contacts=["assistant"])
            thread = threading.Thread(target=service.sync_loop, args=(box, stop), daemon=True)
            thread.start()
            stack.callback(thread.join, 5)
            stack.callback(stop.set)
            http = server.ThreadingHTTPServer((relay.HOST, 0), server.make_handler(core, remote=True))
            base = "http://127.0.0.1:" + str(stack.enter_context(lab.serving(http))) + "/"
            token = core.issue_key(USER, USER)["key"]
            endpoints.append((width, base, token))
        subprocess.run([os.environ.get("PLAYWRIGHT_PYTHON", sys.executable), "-m", "tests.friends_app_browser"],
                       input=json.dumps(endpoints), text=True, check=True, timeout=120)


if __name__ == "__main__":
    check()
