"""Launcher keeps both temporary cores and relay alive during the local UI test."""
import os
import subprocess
import sys

from rooms.friends.lab import lab

if __name__ == "__main__":
    os.environ.pop("ROOMS_FCM_SERVICE_ACCOUNT", None)
    with lab() as demo:
        result = subprocess.run([os.environ.get("PLAYWRIGHT_PYTHON", sys.executable), "tests/friends_browser.py",
                                 "data/friends-check", *[x for row in demo for x in row[1:3]]], timeout=90)
        sys.exit(result.returncode)
