"""Look inside an APK for things that must not be published. The list and the reasons are in docs/mobile-app.md.

usage: check_apk.py <file.apk> [--patterns <file>]

--patterns: one regular expression per line, for private words of your own. Only the line number is printed.
Exit code 1 and one line per problem when something is found.
"""
import argparse
import json
from pathlib import Path
import re
import sys
import zipfile

# Everything the app and its libraries put in assets. A file that is not listed has to be looked at first.
ASSETS = {"assets/auth.js", "assets/capacitor.config.json", "assets/capacitor.plugins.json", "assets/display-features.js",
          "assets/native-bridge.js", "assets/dexopt/baseline.prof", "assets/dexopt/baseline.profm", "assets/public/cordova.js",
          "assets/public/cordova_plugins.js", "assets/public/driver-license.txt", "assets/public/driver.css",
          "assets/public/driver.js.iife.js", "assets/public/index.html"}
# Hosts named in comments, licences and XML namespaces of the libraries. None of them is a core.
HOSTS = {"cordova.apache.org", "www.apache.org", "crbug.com", "issues.chromium.org", "schemas.android.com", "www.w3.org",
         "capacitorjs.com", "stackoverflow.com", "youtrack.jetbrains.com"}
BANNED = [
    ("Firebase settings", re.compile(r"google_app_id|google_api_key|gcm_defaultSenderId|AIza[\w-]{20}|google-services")),
    ("Firebase library", re.compile(r"com[./]google[./]firebase")),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY")),
    ("Tailscale host", re.compile(r"[\w-]+(?:\.[\w-]+)+\.ts\.net|\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")),
    ("path on the build computer", re.compile(r"/home/\w|/Users/\w|/mnt/[a-z]/")),
]
URL = re.compile(r"https?://([\w.-]+)")
KEYS = re.compile(r"\.(?:jks|keystore|p12|pfx|pem|key|pass)$", re.I)


def texts(data):
    """Compiled resources keep text as UTF-8 or UTF-16 (which may start on an odd byte)."""
    return [data.decode("utf-8", "ignore"), data.decode("utf-16-le", "ignore"), data[1:].decode("utf-16-le", "ignore")]


def check(path, private=()):
    found = []
    with zipfile.ZipFile(path) as apk:
        for name in apk.namelist():
            data = apk.read(name)
            if name.startswith("assets/") and name not in ASSETS:
                found.append(f"{name}: not in the list of expected assets")
            if KEYS.search(name):
                found.append(f"{name}: looks like a key file")
            if name == "assets/capacitor.config.json" and set(json.loads(data)) - {"appId", "appName", "webDir"}:
                found.append(f"{name}: has settings other than appId, appName and webDir")
            for text in [name, *texts(data)]:
                for label, rule in BANNED:
                    hit = rule.search(text)
                    if hit:
                        found.append(f"{name}: {label}: {hit.group(0)[:60]}")
                for host in set(URL.findall(text)) - HOSTS:
                    found.append(f"{name}: unknown address: {host[:60]}")
                for number, rule in private:
                    if rule.search(text):
                        found.append(f"{name}: private pattern, line {number}")
    return list(dict.fromkeys(found))


def read_patterns(path):
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [(n, re.compile(line.strip(), re.I)) for n, line in enumerate(lines, 1) if line.strip() and not line.strip().startswith("#")]


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("apk")
    ap.add_argument("--patterns")
    a = ap.parse_args()
    problems = check(a.apk, read_patterns(a.patterns) if a.patterns else ())
    print("\n".join(problems) or "OK: nothing private found")
    sys.exit(1 if problems else 0)
