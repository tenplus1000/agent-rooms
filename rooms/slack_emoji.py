"""Slack 送過來的文字裡，表情符號是短碼（👋 變成 :wave:），進房間前轉回 Unicode。

對照表 slack_emoji.json 是 Slack 用的那套（iamcal/emoji-data，來源版本與授權寫在檔裡）。
吃的是 Slack 給的原始文字（還沒 unescape）：這時尖括號只會是 Slack 自己標的連結、提及，認得出來。
"""
import json
import os
import re

# 這些整段照原樣：裡面的冒號不是表情
KEEP = re.compile(
    r"```.*?```|`[^`\n]+`"                                              # 程式碼區塊、行內程式碼
    r"|<[^<>|]*"                                                        # Slack 連結、提及的目標（| 後面的顯示文字照轉）
    r"|[A-Za-z][A-Za-z0-9+.-]*://[!-;=?-~]+"                            # 沒被 Slack 包起來的網址
    r"|(?<![0-9A-Za-z])(?:"
    r"[0-9A-Fa-f]{1,4}(?:::?[0-9A-Fa-f]{1,4}){2,}(?![0-9A-Za-z]|:(?!:))"  # IPv6、MAC（裡面的 :ab: :cd: 剛好是表情名）
    r"|\d{1,2}(?::\d{2})+(?!\d))",                                         # 時間 12:30、12:30:45
    re.DOTALL)
# 後面可以接膚色；兩個人的表情可能有兩個膚色
CODE = re.compile(r":([a-z0-9_+-]+):((?::skin-tone-[2-6](?:-[2-6])?:){0,2})")
_table = None


def table():
    global _table
    if _table is None:
        with open(os.path.join(os.path.dirname(__file__), "slack_emoji.json"), encoding="utf-8") as fh:
            _table = json.load(fh)
    return _table


def _convert(m):
    name, suffix = m.group(1), m.group(2)
    char = table()["emoji"].get(name)
    if char is None:                    # 工作區自己上傳的表情（或根本不是表情）：原樣留著
        return m.group(0)
    if not suffix:
        return char
    tones = "-".join(re.findall(r"[2-6]", suffix))
    toned = table()["tones"].get(char, {}).get(tones)
    # 這個表情沒有這種膚色：照 Slack 的顯示，表情後面接色塊
    return toned or char + "".join(table()["emoji"][f"skin-tone-{t}"] for t in tones.split("-"))


def to_unicode(text):
    out, done = [], 0
    for kept in KEEP.finditer(text):
        out.append(CODE.sub(_convert, text[done:kept.start()]))
        out.append(kept.group(0))
        done = kept.end()
    out.append(CODE.sub(_convert, text[done:]))
    return "".join(out)
