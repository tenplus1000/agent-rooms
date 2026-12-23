"""Print the Android versionCode: how many commits have changed what goes into the APK.

usage: version.py [commit]      (default: HEAD)

Android refuses an update whose versionCode is lower than the installed one. A commit count only grows
on a branch, so nobody has to remember to raise a number. The published source has another history, so
its number is written to version.properties next to this file when it is published, and wins here.
"""
from pathlib import Path
import subprocess
import sys

APP = Path(__file__).resolve().parent
PATHS = ["app", ":(exclude)app/android/app/src/androidTest", "rooms/web/icon-512.png",
         "rooms/web/icon-maskable-512.png", "rooms/web/badge-96.png"]


def git(*args):
    return subprocess.run(["git", "-C", str(APP.parent), *args], check=True, capture_output=True, text=True).stdout.strip()


def code(ref="HEAD"):
    stamped = APP / "version.properties"
    if stamped.is_file():
        for line in stamped.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "code":
                return int(value)
    try:
        if git("rev-parse", "--is-shallow-repository") == "true":
            sys.exit("version.py: this is a shallow clone, so commits cannot be counted. Run: git fetch --unshallow")
        # --full-history: a merge must not hide commits that were already counted
        return int(git("rev-list", "--count", "--full-history", ref, "--", *PATHS))
    except (OSError, subprocess.CalledProcessError):
        sys.exit("version.py: no version.properties and no git history. Put code=<number> in app/version.properties")


if __name__ == "__main__":
    print(code(*sys.argv[1:2]))
