"""介面語言：原始碼裡的中文就是字串表的鍵，英文在 rooms/i18n_en.json（程式）和 rooms/web/i18n_en.json（網頁）。

程式：  tr("沒有這間房：{0}", room_id)   照目前語言回字串；字串表裡沒有就回中文，不會壞。
        模組層的常數在匯入時還不知道語言，照寫中文，用的地方再 tr(常數)。
網頁：  index.html 照寫中文，不用包任何東西；核心送出網頁時才把裡面的字串換成英文（translate_page）。
        同一個中文在兩處意思不同時，在那個字串後面緊接著寫註解（"隱藏"/*狀態*/），鍵就連註解一起算。
英文裡 {0} 是第幾個參數，{0:room|rooms} 照那個參數是不是 1 選單複數。

語言設定存在核心（state.json 的 settings.language）。核心自己 set_lang；其他程式（命令列、轉送程式、Slack、MCP、
本機小幫手）從核心每個回應的 X-Rooms-Lang 標頭得知（heard），還沒聽過就先問一次（follow），問不到才照 ROOMS_LANG、這台的語系。
"""

import functools
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

LANGS = {"zh": "中文", "en": "English"}
HEADER = "X-Rooms-Lang"
HERE = Path(__file__).resolve().parent
CJK = re.compile("[\u3400-\u9fff\u3001-\u3011\u30fb\uff01-\uff1f]")
ASK_EVERY = 60
_lang = None          # 還沒決定
_heard_at = 0.0
_asking = False
ask = None            # 核心的網址；核心自己和測試不設，就不會去問


def pick(value):
    """使用者或系統給的語言寫法（zh-TW、zh_Hant.UTF-8、English、en…）→ zh／en；認不得回空字串。"""
    text = str(value or "").strip().lower()
    if text.startswith(("zh", "chinese", "中文")):
        return "zh"
    if text.startswith(("en", "english")):
        return "en"
    return ""


def _run(*cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def system_language(probe=True):
    """這台電腦的語系：zh 開頭用中文，其他一律英文。
    終端機的 LC_ALL／LC_MESSAGES／LANG 先看；沒設或是 C／POSIX 時，macOS 看系統偏好的語言，WSL 看 Windows 的顯示語言
    （要另外跑程式、可能要幾秒：probe=False 就不問，當英文）。"""
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = os.environ.get(name, "").strip()
        if value and value.split(".")[0].upper() not in ("C", "POSIX"):
            return "zh" if value.lower().startswith("zh") else "en"
    if not probe:
        return "en"
    from rooms import paths
    where, said = paths.system(), ""
    if where == "darwin":
        said = (re.findall(r"[A-Za-z][\w-]+", _run("defaults", "read", "-g", "AppleLanguages")) or [""])[0]
    elif where in ("wsl", "windows"):
        import shutil
        shell = shutil.which("powershell.exe") or "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
        said = _run(shell, "-NoProfile", "-Command", "(Get-UICulture).Name")
    return "zh" if said.lower().startswith("zh") else "en"


def default_language(probe=True):
    """沒有存過設定時用的語言：ROOMS_LANG（安裝時寫進 local.env），沒有就照系統語系。"""
    return pick(os.environ.get("ROOMS_LANG")) or system_language(probe)


def set_lang(lang):
    global _lang, _heard_at
    _lang, _heard_at = pick(lang) or None, time.monotonic()


def heard(headers):
    """從核心的回應標頭更新目前語言；舊核心沒有這個標頭就不動。"""
    got = pick(headers.get(HEADER)) if headers else ""
    if got:
        set_lang(got)


def follow(base):
    """這個程式跟著 base 那個核心的語言走：沒聽核心說過、或超過 ASK_EVERY 秒沒聽到就問一次。各程式的 main 呼叫。"""
    global ask
    ask = base.rstrip("/")


def lang():
    global _lang, _heard_at, _asking
    if ask and not _asking and (_lang is None or time.monotonic() - _heard_at > ASK_EVERY):
        _asking, _heard_at = True, time.monotonic()      # 問不到也算問過，不要每個字串都去等一次
        try:
            with urllib.request.urlopen(ask + "/api/settings/language", timeout=1.5) as resp:
                heard(resp.headers)
        except OSError:
            pass
        finally:
            _asking = False
    if _lang is None:
        _lang = default_language(probe=False)
    return _lang


@functools.lru_cache(maxsize=None)
def _table(name):
    try:
        return json.loads((HERE / name).read_text(encoding="utf-8"))
    except OSError:
        return {}


_SLOT = re.compile(r"\{\{|\}\}|\{(\d+)(![rs])?(?::([^{}]*))?\}")


def fill(template, args):
    def one(m):
        if m.group(1) is None:
            return m.group(0)[0]
        value, spec = args[int(m.group(1))], m.group(3) or ""
        if "|" in spec:
            return spec.split("|")[0 if str(value) == "1" else 1]
        value = repr(value) if m.group(2) == "!r" else value
        return format(value, spec)
    return _SLOT.sub(one, template)


def tr(text, *args):
    """照目前語言回這個字串；有參數才填 {0}、{1}…（沒有參數的字串裡大括號照原樣）。"""
    return _say(text, args, lang())


def both(text, *args):
    """每種語言的寫法都給：認舊資料、認別人送來的字時用（換過語言，紀錄裡兩種都有）。"""
    return tuple(_say(text, args, one) for one in LANGS)


def _say(text, args, lang_):
    if lang_ == "en":
        text = _table("i18n_en.json").get(text, text)
    return fill(text, args) if args else str(text)



# ── 網頁：送出時才換 ─────────────────────────────────
# JS 只認得出字串在哪，不解析語法：註解、正規式、樣板字串（可以一層包一層）分得開就夠了。

_REGEX_AFTER = set("(,=:[!&|?{};+-*%~^<>\n")
_REGEX_WORDS = {"return", "typeof", "case", "in", "of", "delete", "void", "throw", "new", "else", "do", "yield", "await"}


def _js(src, i, out, swap, closing=""):
    """從 i 開始抄 JS 到 out，字串交給 swap；closing 是 "}" 時抄到配對的 } 為止（樣板字串裡的運算式）。回停下來的位置。"""
    depth, last, n = 0, "\n", len(src)           # last：前一個有意義的字元或單字，判斷 / 是除號還是正規式
    while i < n:
        c = src[i]
        if c in "\"'":
            j = i + 1
            while src[j] != c:
                j += 2 if src[j] == "\\" else 1
            note = re.compile(r"/\*(.*?)\*/").match(src, j + 1)       # 同字不同意思："隱藏"/*狀態*/ 另外翻
            out.append(c + swap(src[i + 1:j], [], c, note.group(1) if note else "") + c)
            i, last = j + 1, ")"
        elif c == "`":
            text, args, j = [], [], i + 1
            while src[j] != "`":
                if src[j] == "\\":
                    text.append(src[j:j + 2]); j += 2
                elif src.startswith("${", j):
                    inner = []
                    j = _js(src, j + 2, inner, swap, "}") + 1
                    text.append("{%d}" % len(args)); args.append("".join(inner))
                else:
                    text.append({"{": "{{", "}": "}}"}.get(src[j], src[j])); j += 1
            out.append("`" + swap("".join(text), args, "`") + "`")
            i, last = j + 1, ")"
        elif src.startswith("//", i):
            j = src.find("\n", i)
            j = n if j < 0 else j
            out.append(src[i:j]); i = j
        elif src.startswith("/*", i):
            j = src.index("*/", i) + 2
            out.append(src[i:j]); i = j
        elif c == "/" and (last in _REGEX_AFTER or last in _REGEX_WORDS):
            j, group = i + 1, False
            while src[j] != "/" or group:
                group = {"[": True, "]": False}.get(src[j], group)
                j += 2 if src[j] == "\\" else 1
            out.append(src[i:j + 1]); i, last = j + 1, ")"
        elif c.isalnum() or c in "_$":
            j = i
            while j < n and (src[j].isalnum() or src[j] in "_$"):
                j += 1
            out.append(src[i:j]); last = src[i:j]; i = j
        else:
            if closing and c == closing and not depth:
                return i
            depth += (c == "{") - (c == "}")
            out.append(c); i += 1
            if not c.isspace():
                last = c
    return i


def _escape(text, quote):
    """英文裡沒跳脫的引號補上跳脫。"""
    return re.sub(r"\\.|" + re.escape(quote), lambda m: m.group(0) if m.group(0) != quote else "\\" + quote, text, flags=re.S)


def _web_swap(table, seen=None):
    def swap(key, args, quote, note=""):
        if CJK.search(key):
            key += f"/*{note}*/" if note else ""
            if seen is not None:
                seen.append(key)
            key = _escape(table.get(key, key.removesuffix(f"/*{note}*/")), quote)
        if quote != "`":
            return key

        def slot(m):
            if m.group(1) is None:
                return m.group(0)[0]
            arg, spec = args[int(m.group(1))], m.group(3) or ""
            if "|" not in spec:
                return "${" + arg + "}"
            one, many = (json.dumps(x, ensure_ascii=False) for x in spec.split("|"))
            return "${(" + arg + ") == 1 ? " + one + " : " + many + "}"
        return _SLOT.sub(slot, key)
    return swap


def translate_js(src, table, seen=None):
    out = []
    _js(src, 0, out, _web_swap(table, seen))
    return "".join(out)


_HTML = re.compile(r"(?P<note><!--.*?-->)|(?P<style><style.*?</style>)|<script[^>]*>(?P<js>.*?)</script>"
                   r"|(?P<attr>\b(?:title|placeholder|aria-label|alt|content)=\")(?P<value>[^\"]*)\"|>(?P<text>[^<>]+)<", re.S)


def translate_html(src, table, seen=None):
    def look(key):
        if not CJK.search(key):
            return key
        if seen is not None:
            seen.append(key)
        return table.get(key, key)

    out, pos = [], 0
    while (m := _HTML.search(src, pos)):
        out.append(src[pos:m.start()])
        whole, pos = m.group(0), m.end()
        if m.group("js") is not None:
            at = m.start("js") - m.start()
            whole = whole[:at] + translate_js(m.group("js"), table, seen) + "</script>"
        elif m.group("style"):
            whole = re.sub(r'(?<=content: ")[^"]+(?=")', lambda c: look(c.group(0)), whole)
        elif m.group("attr"):
            whole = m.group("attr") + look(m.group("value")).replace('"', "&quot;") + '"'
        elif m.group("text"):
            text = m.group("text")
            whole, pos = ">" + text.replace(text.strip(), look(text.strip())) if text.strip() else whole[:-1], pos - 1
        out.append(whole)
    return "".join(out) + src[pos:]


@functools.lru_cache(maxsize=16)
def _page(path, stamp, table_stamp, lang_):
    src = Path(path).read_text(encoding="utf-8")
    table = json.loads((HERE / "web/i18n_en.json").read_text(encoding="utf-8"))
    try:
        if path.endswith(".html"):
            return translate_html(src, table).replace('<html lang="zh-Hant">', '<html lang="en">', 1).encode("utf-8")
        return translate_js(src, table).replace('"lang": "zh-Hant"', '"lang": "en"').encode("utf-8")   # sw.js、manifest（JSON 的字串寫法一樣）
    except (IndexError, ValueError) as error:                 # 認不出來就送中文版，畫面照樣能用
        print(f"換英文失敗，改送中文：{path}，{error!r}", file=sys.stderr, flush=True)
        return src.encode("utf-8")


def page(path, lang_):
    """網頁檔（index.html、sw.js、manifest）照語言的內容；檔案沒變就用上次換好的。"""
    path = Path(path)
    if lang_ != "en" or path.suffix not in (".html", ".js", ".webmanifest"):
        return path.read_bytes()
    return _page(str(path), path.stat().st_mtime_ns, (HERE / "web/i18n_en.json").stat().st_mtime_ns, lang_)
