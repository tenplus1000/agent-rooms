"""Run under /tmp/agent-rooms-uicheck.lock. The relay owner and three cores nobody configured, one disposable HTTPS relay.
The guests use the local page with their own local helper, and nobody types a key."""
from contextlib import ExitStack, contextmanager
from pathlib import Path
import json
import os
import subprocess
import sys

from rooms import server
from rooms.core import Core, USER
from rooms.friends import envelope as wire, lab, relay, service, turn
from tests.friends_https import https_relay
from tests.friends_tmp import temporary_store


# The real helper without its clipboard and key watchers, which would touch this computer.
HELPER = """
from http.server import ThreadingHTTPServer
from rooms import local
server = ThreadingHTTPServer(("127.0.0.1", 0), local.Handler)
print(server.server_port, flush=True)
server.serve_forever()
"""


@contextmanager
def helper(home, core):
    home.mkdir()
    env = dict(os.environ, HOME=str(home), ROOMS_URL=core, ROOMS_LOCAL_ORIGINS=core)
    with subprocess.Popen([sys.executable, "-c", HELPER], env=env, stdout=subprocess.PIPE, text=True) as process:
        try:
            yield "http://127.0.0.1:" + process.stdout.readline().strip()
        finally:
            process.terminate()


def check():
    with ExitStack() as stack:
        root = Path(stack.enter_context(temporary_store()))
        secret = relay.token()
        origin = stack.enter_context(https_relay(root, secret))
        cores, endpoints = [], []
        # The last two guests: a computer that pastes the link, and a phone opened by the Android link handler.
        for name, width, agent, remote in (("owner", 1400, "管家", True), ("guest", 412, "維修", False),
                                           ("desktop", 1400, "助理", False), ("android", 412, "助理", False)):
            core = Core(root / name)
            cores.append(core)
            core.register("assistant", "claude", agent)
            if name == "owner":
                folder = core.data / "friends"
                folder.mkdir()
                (folder / "owner.key").write_text(secret)
                turn.write(folder / "config.json", dict(name="小安", origin=origin))
                stack.callback(service.start(core).set)
                core.friends.request("settings", contacts=["assistant"])
            http = server.ThreadingHTTPServer((relay.HOST, 0), server.make_handler(core, remote=remote))
            origin_ = "http://127.0.0.1:" + str(stack.enter_context(lab.serving(http)))
            if remote:
                endpoints.append((width, origin_ + "/", core.issue_key(USER, USER)["key"], ""))
            else:
                endpoints.append((width, origin_ + "/", "", stack.enter_context(helper(root / (name + "-home"), origin_))))
        # Two invitations a guest must refuse: another relay once connected, and a relay without HTTPS.
        box = cores[0].friends
        real = box.request("invite")["friends"][-1]
        message = wire.verify(wire.decode(real["invitation"].split("#invite=")[1]))
        keys = box.state["friends"][real["id"]]["keys"]
        refused = ["agentrooms://friends/#invite=" + wire.encode(wire.signed(keys, dict(message, relay=other)))
                   for other in ("https://other.invalid", "http://relay.invalid")]
        box.request("remove", fid=real["id"])
        subprocess.run([os.environ.get("PLAYWRIGHT_PYTHON", sys.executable), "-m", "tests.friends_app_browser"],
                       input=json.dumps(dict(endpoints=endpoints, origin=origin, refused=refused)), text=True, check=True, timeout=180)
        guest = turn.read(cores[1].data / "friends" / "config.json")
        for name in ("guest", "desktop", "android"):
            assert (root / (name + "-home") / ".config/agent-rooms/keys/user.key").stat().st_mode & 0o777 == 0o600
        assert guest == dict(name="小林", origin=origin, wake_enabled=True, guarded_sessions={}), guest


if __name__ == "__main__":
    check()
