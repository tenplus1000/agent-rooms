"""使用者鑰匙檔：`room key` 寫的，也給本機小幫手交給本機頁（朋友信箱要本人的鑰匙，本機來的也一樣）。

只經小幫手的 /local/owner_key 交出去，那裡只認本機頁的來源；遠端入口的轉送名單（tool_proxy）沒有這一條。
本機程式本來就能用使用者身分向核心的本機入口發鑰匙，這裡沒有多給它們什麼。
"""
import json
import os
import threading
import urllib.error
import urllib.request

from rooms.identity import USER

DIR = os.path.expanduser("~/.config/agent-rooms/keys")
PAGE = "user-page"        # 使用者自己的鑰匙檔對這套核心無效時（可能是給別套核心的），另存這個，不蓋掉他的
_lock = threading.Lock()


def path_for(name):
    return os.path.join(DIR, name + ".key")


def write(path, key):
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(key + "\n")
    os.chmod(path, 0o600)


def _read(path):
    try:
        with open(path, encoding="ascii") as fh:
            return fh.read().strip()
    except (OSError, ValueError):
        return ""


def _works(core, key):
    if not key or not key.isprintable() or " " in key:
        return False
    try:
        with urllib.request.urlopen(urllib.request.Request(
                core + "/api/friends", headers={"Authorization": "Bearer " + key}), timeout=5):
            return True
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            return False
        if error.code == 424:           # 鑰匙對，朋友功能自己有問題：畫面會說原因
            return True
        raise


def get(core):
    """本機核心認得的使用者鑰匙。先用檔案裡現成的，都沒有才發一把並存起來。"""
    with _lock:
        for name in dict.fromkeys(("user", USER, PAGE)):
            key = _read(path_for(name))
            if _works(core, key):
                return key
        body = json.dumps({"as": USER, "identity": USER, "label": "local page"}).encode()
        with urllib.request.urlopen(urllib.request.Request(
                core + "/api/keys", data=body, headers={"Content-Type": "application/json"}), timeout=5) as resp:
            key = json.load(resp)["result"]["key"]
        own = path_for("user")
        write(path_for(PAGE) if os.path.lexists(own) else own, key)
        return key
