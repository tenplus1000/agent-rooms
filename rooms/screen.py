"""從終端機輸出重建畫面，只為了看一件事：Claude Code 的輸入框現在是空的、有字，還是根本不在。

輸入外殼（rooms/ptyshell.py）把子程式的輸出原樣送給真的終端機，同時抄一份到這裡。這裡不畫任何東西，
只記每一格是什麼字、是不是暗色（提示字用暗色畫）、游標在哪。認不得的控制碼一律略過。

輸入框的樣子（2.1.355，一般畫面和全螢幕都一樣）：
    ──────────────        上下兩條橫線
    ❯ 打到一半的字         第一行開頭是 ❯ 加一個不換行空白（選單和歷史用的是普通空白）；shell 模式是 !
    ──────────────        提示字（Try "…"）是暗色的，不算他打的
權限詢問、選單、信任資料夾這些畫面沒有這個框：回 none，外殼就不送。
"""
import codecs
import re
import unicodedata

TOKEN = re.compile(
    r"\x1b\[(?P<args>[0-?]*)(?P<mid>[ -/]*)(?P<csi>[@-~])"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"               # OSC：視窗標題、超連結
    r"|\x1b[PX^_][^\x1b]*\x1b\\"                        # DCS、APC…
    r"|\x1b(?P<esc>[ -/]*[0-OQ-WYZ`-~\\])"
    r"|(?P<ctl>[\x00-\x1a\x1c-\x1f\x7f])"
    r"|(?P<text>[^\x00-\x1f\x7f]+)")
LINE = "───"
PROMPT = re.compile("^[❯›>!#&]\u00a0")
BLANK = (" ", False)
HELD = 65536              # 半截的控制碼最多留這麼長，再長就當作壞的丟掉


def width(ch):
    if ch < "\u0300":
        return 1
    if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in "WF" else 1


class Screen:
    def __init__(self, rows, cols):
        self.rows, self.cols = max(rows, 1), max(cols, 1)
        self._main = None             # 在替代螢幕時，主畫面先收在這
        self._decode = codecs.getincrementaldecoder("utf-8")("replace").decode
        self._rest = ""
        self._reset()

    def _reset(self):
        self.grid = [[BLANK] * self.cols for _ in range(self.rows)]
        self.x = self.y = 0
        self.wrap = self.faint = False
        self.top, self.bottom = 0, self.rows - 1
        self.saved = (0, 0, False)

    def resize(self, rows, cols):
        """真的終端機會重排，這裡只裁切補空白：子程式收到大小改變會整個重畫，畫完就對得上。"""
        rows, cols = max(rows, 1), max(cols, 1)
        if (rows, cols) == (self.rows, self.cols):
            return
        drop = max(0, self.y - rows + 1)
        fit = lambda grid, drop: [(row + [BLANK] * cols)[:cols] for row in (grid[drop:] + [[] for _ in range(rows)])[:rows]]
        self.grid = fit(self.grid, drop)
        if self._main:
            self._main = (fit(self._main[0], 0), min(self._main[1], cols - 1), min(self._main[2], rows - 1))
        self.rows, self.cols = rows, cols
        self.x, self.y, self.wrap = min(self.x, cols - 1), min(self.y - drop, rows - 1), False
        self.top, self.bottom = 0, rows - 1

    # ── 讀輸出 ──────────────────────────────────────────

    def feed(self, data):
        text = self._rest + self._decode(data)
        at, end = 0, len(text)
        while at < end:
            m = TOKEN.match(text, at)
            if not m:                                     # 半截的控制碼：等下一段接上
                if end - at < HELD:
                    break
                at += 1
                continue
            at = m.end()
            if m["text"]:
                self._put(m["text"])
            elif m["ctl"]:
                self._control(m["ctl"])
            elif m["csi"]:
                self._csi(m["csi"], m["args"], m["mid"])
            elif m["esc"]:
                self._esc(m["esc"])
        self._rest = text[at:]

    def _put(self, text):
        for ch in text:
            w = width(ch)
            if not w or w > self.cols:
                continue
            if self.wrap or self.x + w > self.cols:
                self.x, self.wrap = 0, False
                self._down()
            row = self.grid[self.y]
            row[self.x] = (ch, self.faint)
            if w == 2:
                row[self.x + 1] = ("", self.faint)
            self.x += w
            if self.x >= self.cols:
                self.x, self.wrap = self.cols - 1, True

    def _scroll(self, top, n):
        """top 到捲動範圍底端往上捲 n 行（負的往下捲）。"""
        size = self.bottom - top + 1
        n = max(-size, min(size, n))
        blank = [[BLANK] * self.cols for _ in range(abs(n))]
        part = self.grid[top:self.bottom + 1]
        self.grid[top:self.bottom + 1] = part[n:] + blank if n >= 0 else blank + part[:n]

    def _down(self):
        if self.y == self.bottom:
            self._scroll(self.top, 1)
        elif self.y < self.rows - 1:
            self.y += 1

    def _control(self, ch):
        self.wrap = False
        if ch == "\r":
            self.x = 0
        elif ch in "\n\x0b\x0c":
            self._down()
        elif ch == "\b":
            self.x = max(0, self.x - 1)
        elif ch == "\t":
            self.x = min(self.cols - 1, (self.x // 8 + 1) * 8)

    def _esc(self, code):
        if code == "7":
            self.saved = (self.x, self.y, self.faint)
        elif code == "8":
            self.x, self.y, self.faint = self.saved
            self.x, self.y, self.wrap = min(self.x, self.cols - 1), min(self.y, self.rows - 1), False
        elif code in ("D", "E"):
            self.x = 0 if code == "E" else self.x
            self._down()
        elif code == "M":
            if self.y == self.top:
                self._scroll(self.top, -1)
            else:
                self.y = max(0, self.y - 1)
        elif code == "c":
            self._main = None
            self._reset()

    def _csi(self, op, args, mid):
        if op == "m":
            if not mid and args[:1] not in ("?", ">", "=", "<"):
                self._style(args)
            return
        if args[:1] == "?":
            if op in "hl" and not mid:
                for mode in args[1:].split(";"):
                    self._mode(mode, op == "h")
            return
        if mid or args[:1] in (">", "=", "<"):
            return
        nums = [int(a) if a.isdigit() else 0 for a in args.split(";")]
        n, row = max(nums[0], 1), self.grid[self.y]
        if op not in "bcnqtu":
            self.wrap = False
        if op == "A":
            self.y = max(self.top if self.y >= self.top else 0, self.y - n)
        elif op in "Be":
            self.y = min(self.bottom if self.y <= self.bottom else self.rows - 1, self.y + n)
        elif op in "Ca":
            self.x = min(self.cols - 1, self.x + n)
        elif op == "D":
            self.x = max(0, self.x - n)
        elif op == "E":
            self.x, self.y = 0, min(self.rows - 1, self.y + n)
        elif op == "F":
            self.x, self.y = 0, max(0, self.y - n)
        elif op in "G`":
            self.x = min(self.cols, n) - 1
        elif op == "d":
            self.y = min(self.rows, n) - 1
        elif op in "Hf":
            self.y = min(self.rows, n) - 1
            self.x = min(self.cols, max(nums[1] if len(nums) > 1 else 1, 1)) - 1
        elif op == "K":
            a, b = {0: (self.x, self.cols), 1: (0, self.x + 1), 2: (0, self.cols)}.get(nums[0], (0, 0))
            row[a:b] = [BLANK] * (b - a)
        elif op == "J":
            if nums[0] == 0:
                row[self.x:] = [BLANK] * (self.cols - self.x)
                rest = range(self.y + 1, self.rows)
            elif nums[0] == 1:
                row[:self.x + 1] = [BLANK] * (self.x + 1)
                rest = range(self.y)
            else:
                rest = range(self.rows) if nums[0] == 2 else ()
            for y in rest:
                self.grid[y] = [BLANK] * self.cols
        elif op == "X":
            n = min(n, self.cols - self.x)
            row[self.x:self.x + n] = [BLANK] * n
        elif op == "P":
            n = min(n, self.cols - self.x)
            row[self.x:] = row[self.x + n:] + [BLANK] * n
        elif op == "@":
            row[self.x:] = ([BLANK] * n + row[self.x:])[:self.cols - self.x]
        elif op in "LM" and self.top <= self.y <= self.bottom:
            self._scroll(self.y, n if op == "M" else -n)
            self.x = 0
        elif op in "ST":
            self._scroll(self.top, n if op == "S" else -n)
        elif op == "r":
            top, bottom = max(nums[0], 1) - 1, min((nums[1] if len(nums) > 1 else 0) or self.rows, self.rows) - 1
            if top < bottom:
                self.top, self.bottom, self.x, self.y = top, bottom, 0, 0
        elif op == "s":
            self.saved = (self.x, self.y, self.faint)
        elif op == "u" and not args:
            self._esc("8")

    def _style(self, args):
        codes = iter(args.replace(":", ";").split(";"))
        for code in codes:
            if code in ("38", "48", "58"):                # 顏色的參數裡也有 2，不能當成暗色
                for _ in range({"5": 1, "2": 3}.get(next(codes, ""), 0)):
                    next(codes, None)
            elif code == "2":
                self.faint = True
            elif code in ("", "0", "22"):
                self.faint = False

    def _mode(self, mode, on):
        if mode in ("47", "1047", "1049") and on != bool(self._main):
            if on:
                self._main = (self.grid, self.x, self.y)
                self.grid = [[BLANK] * self.cols for _ in range(self.rows)]
            else:
                (self.grid, self.x, self.y), self._main = self._main, None
            self.top, self.bottom, self.wrap = 0, self.rows - 1, False

    # ── 看輸入框 ────────────────────────────────────────

    def line(self, y, faint=True):
        """第 y 行的字；faint=False 就把暗色的字當成空白。"""
        return "".join(" " if dim and not faint and ch else ch for ch, dim in self.grid[y]).rstrip(" ")

    def prompt(self):
        """(狀態, 裡面的字)。empty：框在、沒有他的字；draft：框裡有字；none：認不出輸入框，不能送。
        只認游標所在的那個框：捲上去的舊內容裡就算有一樣的線條也不算。"""
        top = next((y for y in range(self.y, -1, -1) if self.line(y).startswith(LINE)), None)
        low = next((y for y in range(self.y, self.rows) if self.line(y).startswith(LINE)), None)
        if top is None or low is None or low - top < 2 or not PROMPT.match(self.line(top + 1)):
            return "none", ""
        inside = [self.line(y, faint=False) for y in range(top + 1, low)]
        shell = inside[0][:1] in "!#&"                    # shell 模式：框裡沒字，送進去也會被當成指令跑
        text = "\n".join([inside[0][2:]] + inside[1:]).replace("\u00a0", " ").strip()
        return ("draft" if text or shell else "empty"), text
