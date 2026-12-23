#!/usr/bin/env python3
"""安裝時選語言：網頁、room 指令、錯誤訊息和送給成員的規則用中文或英文。

  python3 contrib/set-language.py        照這台電腦的語系（zh 開頭用中文，其他用英文）
  python3 contrib/set-language.py en     指定英文（zh 是中文）

把 ROOMS_LANG 寫進 repo 根目錄的 local.env，核心第一次啟動時照它存成設定（容器裡看不到這台的語系，所以要先寫）。
核心已經在跑就順便改掉它的設定。裝好之後在網頁的「設定」或 `room lang en --user` 改。
"""
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from rooms import i18n, paths  # noqa: E402
from rooms.i18n import tr  # noqa: E402


def write_env(path, lang):
    """local.env 裡的 ROOMS_LANG：有就換掉，沒有就加在最後；其他行不動。"""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    line = f"ROOMS_LANG={lang}"
    if re.search(r"^ROOMS_LANG=.*$", text, re.M):
        text = re.sub(r"^ROOMS_LANG=.*$", line, text, flags=re.M)
    else:
        text += ("" if not text or text.endswith("\n") else "\n") + line + "\n"
    path.write_text(text, encoding="utf-8")


def tell_core(lang):
    """核心在跑就改它存的設定；沒在跑、或是還沒有這個設定的舊版，回 False。"""
    base = os.environ.get("ROOMS_URL", "http://127.0.0.1:8775").rstrip("/")
    user = (os.environ.get("ROOMS_USER_ID", "").strip() or "user").lower()
    req = urllib.request.Request(base + "/api/settings/language", method="POST",
                                 data=json.dumps({"as": user, "language": lang}).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return bool(json.load(resp).get("ok"))
    except (OSError, ValueError):
        return False


def main(argv, env_file=REPO / "local.env"):
    given = argv[0] if argv else ""
    lang = i18n.pick(given) if given else i18n.system_language()
    i18n.set_lang(lang or i18n.system_language())
    if not lang:
        print(tr("語言只有 {0}", tr("、").join(i18n.LANGS)))
        return 1
    paths.load_local_env()
    write_env(env_file, lang)
    print(tr("語言：{0}，寫進 {1}", i18n.LANGS[lang], env_file) + ("" if given else tr("（照這台電腦的語系）")))
    if tell_core(lang):
        print(tr("核心正在跑，設定也改好了"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
