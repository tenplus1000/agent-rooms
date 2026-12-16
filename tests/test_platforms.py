"""檢查：房間工具裡跟系統有關的函式，每個都要有 macOS、WSL、Linux 的測試。

做法：掃 rooms/*.py 每個函式（含類別的方法）的程式碼，有用到下面這些東西的就算「跟系統有關」；
再掃 tests/*.py 裡 @covers("rooms.模組.函式", os=...) 的標記，缺哪個系統就失敗，並列出缺什麼。
新加的功能只顧到一種系統，這個測試就會紅，公開版同步也會被擋（它會跑全部測試）。

抓不到的：完全沒有系統判斷、默默假設某個系統的程式（例如只讀 Linux 才有的檔案路徑）。
"""
import ast
import glob
import os
import re
import unittest

from tests.platforms import OSES

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MARKERS = re.compile(r"paths\.system\(\)|sys\.platform|procs\.LINUX|\bLINUX\b|/proc/|wslpath|cmd\.exe|explorer\.exe|"
                     r"wt\.exe|xdg-open|osascript|/usr/bin/security|launchctl|systemctl|/mnt/c|microsoft|lsof|homebrew|"
                     r"x-terminal-emulator")
# 只在一種系統上會被呼叫的（呼叫它的函式三種系統都測了）：只要求那一種
SINGLE = {
    "rooms.dispatch.mac_command": ("darwin",),
    "rooms.dispatch._launch_mac": ("darwin",),
    "rooms.dispatch.linux_command": ("linux",),
    "rooms.dispatch._launch_linux": ("linux",),
    "rooms.local.windows_explorer": ("wsl",),
    "rooms.quota._security": ("darwin",),
    "rooms.windows._lsof": ("darwin",),
}


def _defs(tree):
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node.name, node
        elif isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    yield f"{node.name}.{sub.name}", sub


def platform_functions():
    found = {}
    for path in sorted(glob.glob(os.path.join(ROOT, "rooms", "*.py"))):
        module = "rooms." + os.path.basename(path)[:-3]
        src = open(path, encoding="utf-8").read()
        for name, node in _defs(ast.parse(src)):
            body = "\n".join(line.split("#")[0] for line in (ast.get_source_segment(src, node) or "").splitlines())
            body = re.sub(r'"""[\s\S]*?"""', "", body)            # 說明文字不算
            hits = sorted(set(m.group(0) for m in MARKERS.finditer(body)))
            if hits:
                found[f"{module}.{name}"] = hits
    return found


def coverage():
    got = {}
    for path in sorted(glob.glob(os.path.join(ROOT, "tests", "test_*.py"))):
        tree = ast.parse(open(path, encoding="utf-8").read())
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for deco in node.decorator_list:
                if not (isinstance(deco, ast.Call) and getattr(deco.func, "id", "") == "covers"):
                    continue
                names = [a.value for a in deco.args if isinstance(a, ast.Constant)]
                oses = ()
                for kw in deco.keywords:
                    if kw.arg == "os":
                        v = ast.literal_eval(kw.value)
                        oses = (v,) if isinstance(v, str) else tuple(v)
                for n in names:
                    for o in oses:
                        got.setdefault(n, {}).setdefault(o, []).append(f"{os.path.basename(path)}::{node.name}")
    return got


class EveryPlatformTested(unittest.TestCase):
    def test_every_system_specific_function_has_a_test_on_each_system(self):
        funcs, cov = platform_functions(), coverage()
        missing = []
        for name, hits in funcs.items():
            need = SINGLE.get(name, OSES)
            lack = [o for o in need if o not in cov.get(name, {})]
            if lack:
                missing.append(f"{name}（用到 {'、'.join(hits)}）缺 {'、'.join(lack)} 的測試")
        self.assertEqual(missing, [], "\n" + "\n".join(missing) +
                         "\n在 tests/ 裡加測試，用 tests.platforms 的 simulate(系統) 模擬、@covers(函式, os=系統) 標記。")

    def test_marks_point_at_real_functions(self):
        funcs = platform_functions()
        stale = [n for n in coverage() if n not in funcs and n not in SINGLE]
        self.assertEqual(stale, [], "這些 @covers 指的函式不存在或已經跟系統無關：" + "、".join(stale))


if __name__ == "__main__":
    unittest.main()
