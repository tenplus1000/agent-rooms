#!/usr/bin/env python3
"""翻譯用的工具：把程式裡的中文字串套上字串表，並找出還沒翻的。只給改程式的人用，執行房間不需要它。

  python3 contrib/i18n.py check            列出沒套字串表、沒有英文、或英文佔位符對不上的字串（有就 exit 1）
  python3 contrib/i18n.py wrap             把 Python 裡還沒套的中文字串改成 tr("…{0}…", x)（網頁不用套，核心送出時才換）
  python3 contrib/i18n.py keys [檔案…]     印出用到的字串（JSON）

原始碼裡的中文就是字串表的鍵，英文在 rooms/i18n_en.json（Python）和 rooms/web/i18n_en.json（網頁）。
新功能照平常寫中文，跑一次 wrap，再把 check 列出來的補上英文。合併時撞到 tr 那幾行：取對方的版本，再跑一次 wrap。
不是給人看的字（拿來比對、當資料的）在那一行尾巴寫 i18n-skip；整個函式都是就寫在 def 那一行。
模組層的常數 wrap 不會動：它們算進字串表，用的地方要自己寫 tr(常數)。
"""

import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CJK = re.compile("[\u3400-\u9fff\uff08-\uff1f\u3001-\u3011\u30fb]")
# judge.py：給判官模型的題目，照中文驗過的，換語言要重驗；keyagent.py：送到別台單獨跑，它的字在 keyswitch 換
NOT_SHOWN = ("i18n.py", "judge.py", "keyagent.py")
PY_FILES = sorted(p for p in (ROOT / "rooms").glob("*.py") if p.name not in NOT_SHOWN) + [
    ROOT / "rooms/friends/contact.py", ROOT / "rooms/friends/turn.py", ROOT / "adapters/mcp/server.py", ROOT / "adapters/codex_cli/cli_bridge.py", ROOT / "contrib/add-room-hooks.py",
    ROOT / "contrib/set-language.py"]
WEB = ROOT / "rooms/web/index.html"
WEB_FILES = [WEB, ROOT / "rooms/web/sw.js", ROOT / "rooms/web/manifest.webmanifest"]
PY_EN, WEB_EN = ROOT / "rooms/i18n_en.json", ROOT / "rooms/web/i18n_en.json"
SKIP = "i18n-skip"


# ── Python ─────────────────────────────────────────────

class _Py:
    """一個 Python 檔：找出字串位置（用 ast），需要時就地改寫（只動那幾個字，不重排版）。"""

    def __init__(self, path):
        self.path, self.src = path, path.read_text(encoding="utf-8")
        self.lines = self.src.splitlines(keepends=True)
        self.bytes = [line.encode("utf-8") for line in self.lines]
        self.starts = [0]
        for line in self.lines:
            self.starts.append(self.starts[-1] + len(line))
        self.tree = ast.parse(self.src)
        self.parent = {}
        for node in ast.walk(self.tree):
            for child in ast.iter_child_nodes(node):
                self.parent[child] = node

    def at(self, line, col):                       # ast 的 col 是位元組
        return self.starts[line - 1] + len(self.bytes[line - 1][:col].decode("utf-8"))

    def span(self, node):
        return self.at(node.lineno, node.col_offset), self.at(node.end_lineno, node.end_col_offset)

    def sites(self):
        """（節點, 種類）；種類：wrapped 已套、module 模組層常數、data 拿來比對的、plain 沒套、skip 不用套。"""
        for node in ast.walk(self.tree):
            if isinstance(node, ast.JoinedStr):
                text = "".join(v.value for v in node.values if isinstance(v, ast.Constant))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                text = node.value
            else:
                continue
            up = self.parent.get(node)
            if not CJK.search(text) or isinstance(up, ast.JoinedStr):
                continue
            yield node, self.kind(node, up)

    def kind(self, node, up):
        if isinstance(up, ast.Call) and up.args[:1] == [node] and \
                (getattr(up.func, "id", "") or getattr(up.func, "attr", "")) in ("tr", "both"):
            return "wrapped"
        if isinstance(up, ast.Expr):                # docstring
            return "skip"
        if any(SKIP in self.lines[n - 1] for n in range(node.lineno, node.end_lineno + 1)):
            return "skip"
        inside = up
        while inside is not None and not isinstance(inside, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            inside = self.parent.get(inside)
        outer = inside
        while outer is not None:
            if isinstance(outer, (ast.FunctionDef, ast.AsyncFunctionDef)) and SKIP in self.lines[outer.lineno - 1]:
                return "skip"
            outer = self.parent.get(outer)
        if inside is None:
            return "module"                         # 模組層在匯入時就算好，那時還不知道語言：用的地方再 tr()
        if isinstance(up, (ast.Compare, ast.arguments)) or (isinstance(up, ast.Dict) and node in up.keys):
            return "data"
        return "plain"

    # 改寫：回傳 (鍵的原始碼, [參數的原始碼])
    def convert(self, node):
        a, b = self.span(node)
        if isinstance(node, ast.Constant):
            return self.src[a:b], []
        if any("{" in v.value or "}" in v.value for v in node.values if isinstance(v, ast.Constant)):
            raise SystemExit(f"{self.path}:{node.lineno} 這個 f 字串裡有當文字用的大括號，請自己改寫成 tr()")
        edits, args = [], []
        for v in node.values:
            if not isinstance(v, ast.FormattedValue):
                continue
            s, e = self.span(v)
            tail = "!" + chr(v.conversion) if v.conversion != -1 else ""
            if v.format_spec is not None:
                fs, fe = self.span(v.format_spec)
                tail += ":" + self.src[fs:fe].lstrip(":")
            edits.append((s, e, "{%d%s}" % (len(args), tail)))
            args.append(self.expr(v.value))
        # 去掉每一段的 f；大括號當文字用的上面已經擋掉
        pos = a
        for m in re.finditer(r'(?<![\w"\'])([fF])(?=["\'])', self.src[a:b]):
            p = a + m.start()
            if not any(s <= p < e for s, e, _ in edits):
                edits.append((p, p + 1, ""))
        out = []
        for s, e, text in sorted(edits):
            out += [self.src[pos:s], text]
            pos = e
        return "".join(out) + self.src[pos:b], args

    def expr(self, node):
        """運算式的原始碼，裡面的中文字串也套好。"""
        a, b = self.span(node)
        return self.rewrite(a, b, [n for n in ast.walk(node)])

    def rewrite(self, a, b, nodes):
        todo = []
        for n in nodes:
            if isinstance(n, (ast.Constant, ast.JoinedStr)):
                s, e = self.span(n)
                todo.append((s, e, n))
        out, pos = [], a
        for s, e, n in sorted(todo, key=lambda x: (x[0], -x[1])):
            if s < pos or not (a <= s and e <= b) or n not in self.plain:
                continue
            key, args = self.convert(n)
            out += [self.src[pos:s], "tr(" + key + "".join(", " + x for x in args) + ")"]
            pos = e
        return "".join(out) + self.src[pos:b]

    def wrap(self):
        self.plain = {n for n, k in self.sites() if k == "plain"}
        new = self.rewrite(0, len(self.src), ast.walk(self.tree))
        ast.parse(new)
        return new

    def keys(self):
        """用到的鍵：（字串, 行號, 參數個數；不知道幾個就 None）。"""
        for node, kind in self.sites():
            if isinstance(node, ast.Constant) and kind in ("wrapped", "module"):
                yield node.value, node.lineno, len(self.parent[node].args) - 1 if kind == "wrapped" else None
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "tr" and getattr(node.args[0], "id", "") == "__doc__":
                yield ast.get_docstring(self.tree, clean=False), 1, None


def python_files():
    return [_Py(p) for p in PY_FILES if p.exists()]


def web_keys():
    sys.path.insert(0, str(ROOT))
    from rooms import i18n
    out = []
    for path in WEB_FILES:
        src = path.read_text(encoding="utf-8")
        seen = []
        (i18n.translate_html if path.suffix == ".html" else i18n.translate_js)(src, {}, seen)
        out += [(key, path) for key in seen]
    return out


SLOT = re.compile(r"\{\{|\}\}|\{(\w*)[^{}]*\}")


def slots(text):
    return {m.group(1) for m in SLOT.finditer(text) if m.group(1)}


def problems():
    """還沒套、還沒翻、佔位符對不上、字串表裡沒人用的。"""
    out, used = [], set()
    table = json.loads(PY_EN.read_text(encoding="utf-8"))
    for f in python_files():
        name = f.path.relative_to(ROOT)
        for node, kind in f.sites():
            if kind in ("plain", "data"):
                out.append(f"{name}:{node.lineno} 沒套 tr()")
            elif kind in ("wrapped", "module") and isinstance(node, ast.JoinedStr):
                out.append(f"{name}:{node.lineno} 要翻的字串不能是 f 字串")
        if f.path.name != "identity.py":
            out += [f"{name}:{n} 負責人的叫法要寫 owner_label()，才會跟著語言換" for n, line in enumerate(f.lines, 1) if "OWNER_LABEL" in line]
        for key, line, count in f.keys():
            used.add(key)
            if key not in table:
                out.append(f"{name}:{line} 沒有英文：{key[:60]!r}")
            elif slots(key) != slots(table[key]) and (count or count is None):
                out.append(f"{name}:{line} 英文的佔位符對不上：{key[:60]!r}")
    out += [f"rooms/i18n_en.json 沒人用：{key[:60]!r}" for key in table if key not in used]
    web, seen = json.loads(WEB_EN.read_text(encoding="utf-8")), web_keys()
    for key, path in dict(seen).items():
        if key not in web:
            out.append(f"{path.relative_to(ROOT)} 沒有英文：{key[:60]!r}")
        elif slots(key) != slots(web[key]):
            out.append(f"{path.relative_to(ROOT)} 英文的佔位符對不上：{key[:60]!r}")
    out += [f"rooms/web/i18n_en.json 沒人用：{key[:60]!r}" for key in web if key not in dict(seen)]
    return out


def main(argv):
    what = argv[0] if argv else "check"
    if what == "wrap":
        for f in python_files():
            new = f.wrap()
            if new != f.src:
                f.path.write_text(new, encoding="utf-8")
                print(f"改了 {f.path.relative_to(ROOT)}")
                if not re.search(r"^from rooms\.i18n import tr\b", new, re.M):
                    print("  要補一行 from rooms.i18n import tr")
        return 0
    if what == "keys":
        print(json.dumps(list(dict.fromkeys([k for f in python_files() for k, _, _ in f.keys()] + [k for k, _ in web_keys()])),
                         ensure_ascii=False, indent=0))
        return 0
    found = problems()
    print("\n".join(found) or "都有英文")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
