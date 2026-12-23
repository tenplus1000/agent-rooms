"""One private test station per computer. Never attach to an existing rooms data directory."""
import argparse
import os
from pathlib import Path
import threading

from rooms.core import Core, USER
from . import lab, relay
from .inbox import Assistant, Inbox, plain


def station(directory, name, client, port=18781):
    # Host identity is pinned outside invitations. Never send an existing key to a new endpoint.
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker = directory / "trusted-origin"
    if not marker.exists():
        if any(directory.iterdir()):
            raise ValueError("Use an empty, private directory for this station")
        marker.write_text(client.origin)
    if marker.read_text() != client.origin:
        raise ValueError("Use a separate station directory for each relay")
    core = Core(directory / "core")
    core.revoke_keys(USER, USER)
    helpers = {}
    for sid, label in (("assistant", "聯絡助手"), ("alternate", "值班助手"), ("third", "備援助手")):
        core.register(sid, "test", label)
        helpers[sid] = Assistant(lab.test_assistant, "idle")
    inbox = Inbox(core, plain(name, 60), client, helpers)
    inbox.invite_base = f"http://{relay.HOST}:{port}/friends"
    if not inbox.state["contacts"]:
        inbox.request("settings", contacts=["assistant"])
    return inbox


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--origin", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--owner-file", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    os.environ.pop("ROOMS_FCM_SERVICE_ACCOUNT", None)
    owner = args.owner_file.read_text().strip() if args.owner_file else None
    client = relay.Client(443, origin=args.origin, registration=owner)
    # Reserve the fixed loopback port before touching any private state.
    with lab.ThreadingHTTPServer((relay.HOST, 18781), None) as httpd:
        box = station(args.data, args.name, client)
        httpd.RequestHandlerClass = lab.handler(box)
        print(box.invite_base, "測試鑰匙", box.core.issue_key(USER, USER)["key"], flush=True)
        with lab.serving(httpd):
            try:
                while True:
                    box.sync()
                    threading.Event().wait(2)
            except KeyboardInterrupt:
                pass


if __name__ == "__main__":
    main()
