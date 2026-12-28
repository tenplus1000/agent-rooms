"""全域職位的權限：職位能做什麼由房間定，坐在職位上的是哪個對話由使用者定。

換人當常駐時限制跟著職位走，新來的對話不用自己記得「我不該改檔」；限制也不寫在提示裡靠它自律，
而是由房間在三個地方把關：
  - 改檔：Claude 的 PreToolUse hook（`room hook`）查這裡的 tool_verdict，擋下改檔工具和不確定唯讀的 shell；
    Codex 由轉送程式每一輪用唯讀沙盒送進去。
  - 開成員：核心登記房間開的成員時查（room spawn／adopt 會先問一次，沒開出對話就被擋）。
  - 跨房傳訊：核心收發言時查，只准在自己的專屬管道講話。
這個檔只放規則本身（純函式），核心、命令列、hook 都從這裡讀，判斷只有一份。
"""

import contextvars
import os
import re
import shlex

from rooms.i18n import tr

# 每個受限職位的預設權限；不在這裡的職位（維修）不受限
DEFAULTS = {"resident": {"edit": False, "spawn": True, "cross_room": True}}
LABELS = {"edit": "允許改檔", "spawn": "允許開成員", "cross_room": "允許跨房傳訊"}
# 使用者另外放行、職位可以照常跑的程式（絕對路徑，逐字比對）。例如常駐自己的記憶工具：
# 它會寫自己的資料夾，但不是改 repo。只認完整路徑，同名的別支程式不算
COMMANDS = "commands"
_ALLOWED = contextvars.ContextVar("allowed_commands", default=())
# 命令列旗標 → 權限名（cross_room 在命令列寫 --cross-room）
FLAGS = {"edit": "--edit", "spawn": "--spawn", "cross_room": "--cross-room"}


def merged(stored, kind):
    """kind 這個職位現在的權限：使用者改過的蓋在預設上；不受限的職位回 None。"""
    base = DEFAULTS.get(kind)
    if base is None:
        return None
    got = dict(base)
    mine = (stored or {}).get(kind) or {}
    for key, value in mine.items():
        if key in base:
            got[key] = bool(value)
    got[COMMANDS] = [c for c in mine.get(COMMANDS) or [] if isinstance(c, str) and c.startswith("/")]
    return got


def refusal(title, perm, kind="resident"):
    """擋下時給 agent 看的話：說清楚是職位的限制、誰能改、去哪裡改。"""
    what = {"edit": tr("改檔（改檔工具、會寫檔或改 repo 的 shell 指令）"), "spawn": tr("開新成員"),
            "cross_room": tr("在自己的專屬管道以外的房間發言")}[perm]
    return (tr("{0}權限不允許{1}。這是房間給「{2}」這個職位的限制，換誰坐這個位子都一樣，"
            "只有使用者能改：房間網頁點上方的「{3}」職位鈕 →「權限」，"
            "或使用者執行 `room role-perms {4} {5} on --user`。"
            "需要改的東西交給負責的房間或成員去做。", title, what, title, title, kind, FLAGS[perm]))


# ── 工具把關（PreToolUse）────────────────────────────────

READ_TOOLS = {"Read", "Glob", "Grep", "LS", "NotebookRead"}      # 讀朋友來信那一輪唯一能用的：只讀這台的檔，寫不了、跑不了、連不出去
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
# input 帶一段 shell 指令的工具：照 shell 規則判（PowerShell 的語法不認得，幾乎都會被當成不確定而擋下）
SHELL_TOOLS = {"Bash", "Monitor", "PowerShell"}


def _elsewhere(tool, given):
    """讀檔工具的路徑是不是指到別台機器。Windows 上讀 \\\\主機\\分享\\… 就會連出去，讀到的內容能寫在路徑裡帶走。
    只有 WSL 自己的 \\\\wsl.localhost、\\\\wsl$ 是這台的。"""
    keys = ("file_path", "path", "notebook_path") + (("pattern",) if tool == "Glob" else ())
    for value in (str((given or {}).get(k) or "").strip() for k in keys):
        if re.match(r"[\\/]\?\?[\\/]", value):
            return True
        m = re.match(r"[\\/]{2,}([^\\/]*)", value)
        if m and m[1].lower() not in ("wsl.localhost", "wsl$"):
            return True
    return False


def tool_verdict(tool, tool_input, perms, session=""):
    """回 None＝放行；回字串＝擋下的原因（改檔類）。perms 是職位權限（None＝不受限）。"""
    if perms and perms.get("tools") is False:
        return tr("這一輪在回朋友的信，不能用工具")
    if perms and perms.get("tools") == "read":
        if tool in READ_TOOLS and _elsewhere(tool, tool_input):
            return tr("剛讀過朋友的信：只能讀這台電腦的檔，不能讀網路位置")
        return None if tool in READ_TOOLS else tr("剛讀過朋友的信：在使用者跟你說話之前只能讀檔，不能用 {0}。要做什麼先跟使用者說，等他說可以", tool)
    if not perms or perms.get("edit"):
        return None
    if tool in EDIT_TOOLS:
        return tr("{0} 會改檔", tool)
    if tool in SHELL_TOOLS:
        token = _ALLOWED.set(tuple(perms.get(COMMANDS) or ()))
        try:
            ok, why = shell_readonly(str((tool_input or {}).get("command") or ""), session)
        finally:
            _ALLOWED.reset(token)
        return None if ok else why
    return None


# ── shell 指令是不是唯讀 ─────────────────────────────────
# 寫法保守：認得、而且確定只讀的才放行，其他一律當成可能會寫。

READ_ONLY = {
    "cat", "head", "tail", "less", "more", "grep", "egrep", "fgrep", "zgrep", "zcat", "rg", "ls", "tree", "wc", "cut",
    "tr", "nl", "tac", "rev", "fold", "paste", "join", "column", "expand", "comm", "diff", "cmp", "file", "stat", "du",
    "df", "pwd", "echo", "printf", "which", "whereis", "type", "whoami", "id", "date", "uname", "hostname", "basename",
    "dirname", "realpath", "readlink", "jq", "od", "hexdump", "strings", "md5sum", "sha1sum", "sha256sum", "true",
    "false", "test", "[", "cd", "sleep", "ps", "free", "uptime", "printenv", "nproc", "seq", ":",
}
# 前面加了也不改變指令本身的包裝：跳過它們（和它們的參數）再看真正的指令
WRAPPERS = {"time": 0, "nice": 0, "command": 0, "timeout": 1, "env": 0}
SEPARATORS = {"|", "||", "&&", ";", "&", "\n", "(", ")", "|&", ";;"}
SAFE_TARGETS = {"/dev/null", "/dev/stdout", "/dev/stderr"}
GIT_READ = {"log", "diff", "status", "show", "rev-parse", "ls-files", "blame", "grep", "describe", "shortlog",
            "cat-file", "ls-tree", "show-ref", "rev-list", "whatchanged", "merge-base", "name-rev", "for-each-ref"}
GIT_BRANCH_WRITE = {"-d", "-D", "-m", "-M", "-c", "-C", "--delete", "--move", "--copy", "-u", "--set-upstream-to",
                    "--unset-upstream", "--edit-description", "-f", "--force", "--track", "--no-track"}
SED_PRINT = re.compile(r"\s*(?:(?:\d+|\$|/(?:[^/\\]|\\.)*/)(?:\s*,\s*(?:\d+|\$|/(?:[^/\\]|\\.)*/|\+\d+))?)?\s*!?\s*[pP=l]\s*")
HEREDOC = re.compile(r"<<(-?)[ \t]*(['\"]?)(\\?)([A-Za-z_][A-Za-z0-9_]*)\2")
OPERATOR = set(";&|<>()\n")


def _scan(command):
    """照 shell 的引號規則掃一遍：拿掉 heredoc 的內文（訊息本文，不是指令），
    並看單引號外有沒有指令替換（$(…)、反引號：裡面可以跑任何東西）。回 (去掉內文的指令, 有沒有替換)。
    分隔字加了引號的 heredoc 內文照字面；沒加引號的內文裡有替換也算。"""
    out, i, n, quote, pending, subst = [], 0, len(command), None, [], False
    while i < n:
        ch = command[i]
        if quote == "'":
            quote = None if ch == "'" else quote
            out.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(command[i:i + 2])
            i += 2
            continue
        if ch == "`" or command.startswith("$(", i):
            subst = True
        if quote == '"':
            quote = None if ch == '"' else quote
            out.append(ch)
            i += 1
            continue
        if ch in "'\"":
            quote = ch
        elif command.startswith("<<", i) and not command.startswith("<<<", i):
            m = HEREDOC.match(command, i)
            if m:
                pending.append((m.group(4), bool(m.group(2) or m.group(3)), m.group(1) == "-"))
                out.append(command[i:m.end()])
                i = m.end()
                continue
        elif ch == "\n" and pending:
            out.append(ch)
            i += 1
            for word, literal, dash in pending:
                while i < n:
                    j = command.find("\n", i)
                    j = n if j < 0 else j
                    line, i = command[i:j], min(j + 1, n)
                    if (line.lstrip("\t") if dash else line) == word:
                        break
                    if not literal and ("$(" in line or "`" in line):
                        subst = True
            pending = []
            continue
        out.append(ch)
        i += 1
    return "".join(out), subst


def _tokens(command):
    lex = shlex.shlex(command, posix=True, punctuation_chars="".join(sorted(OPERATOR)))
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    lex.commenters = ""              # 註解後面的東西也拿來判：寧可多擋
    return list(lex)


def shell_readonly(command, session=""):
    """回 (是不是唯讀, 不是的話原因)。session 給了：room 指令只能用這個身分（不能 --user、不能換別人的 --session）。"""
    if not command.strip():
        return True, ""
    body, subst = _scan(command)
    if subst:
        return False, tr("指令裡有指令替換（$(…) 或反引號），看不出會跑什麼")
    try:
        tokens = _tokens(body)
    except ValueError:
        return False, tr("指令解析不了（引號沒配對）")
    words, skip = [], False
    for n, tok in enumerate(tokens):
        if skip:
            skip = False
            continue
        if not tok or not set(tok) <= OPERATOR:
            words.append(tok)
            continue
        target = tokens[n + 1] if n + 1 < len(tokens) else ""
        if "(" in tok or ")" in tok or not set(tok) & set("<>"):
            ok, why = _simple(words, session)          # 分隔：| && ; & 換行、子殼層與 <(…)
            if not ok:
                return False, why
            words = []
        elif ">" in tok:
            if words and words[-1].isdigit():
                words.pop()                              # 2> 的 2 是檔案代號，不是參數
            if not (tok.endswith("&") and (target.isdigit() or target == "-")) and target not in SAFE_TARGETS:
                return False, tr("輸出導向到檔案（{0} {1}）會寫檔", tok, target)
            skip = True
        else:
            skip = True                                  # 輸入導向：來源（檔名、heredoc 分隔字）不是參數
    return _simple(words, session)


def _simple(words, session):
    """一個簡單指令（已經去掉導向）。"""
    while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0]):
        words = words[1:]               # 前面的環境變數設定
    if not words:
        return True, ""
    if words[0] in _ALLOWED.get():
        return True, ""                 # 使用者放行的程式（完整路徑）
    name = os.path.basename(words[0])
    if name in WRAPPERS:
        rest = words[1:]
        while rest and rest[0].startswith("-"):
            rest = rest[1:]
        if name == "env":
            while rest and "=" in rest[0]:
                rest = rest[1:]
        rest = rest[WRAPPERS[name]:]
        return _simple(rest, session) if rest else (True, "")
    if name in ("wsl.exe", "wsl") and "--" in words:
        return _simple(words[words.index("--") + 1:], session)     # Windows 那邊經 wsl.exe 叫房間
    args = words[1:]
    if name == "room":
        return _room(args, session)
    if name in READ_ONLY:
        return _plain(name, args)
    if name == "sed":
        return _sed(args)
    if name == "find":
        bad = [a for a in args if a in ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0",
                                        "-fprintf", "-fls")]
        return (False, tr("find {0} 會執行指令或寫檔", bad[0])) if bad else (True, "")
    if name == "sort":
        return (False, tr("sort -o 會寫檔")) if any(a == "-o" or a.startswith("--output") or
                                                re.fullmatch(r"-[a-zA-Z]*o.*", a) for a in args) else (True, "")
    if name == "uniq":
        return (False, tr("uniq 的第二個檔名參數是輸出檔")) if len([a for a in args if not a.startswith("-")]) > 1 else (True, "")
    if name == "git":
        return _git(args)
    if name == "curl":
        return _curl(args)
    if name == "xargs":
        return _xargs(args, session)
    return False, tr("「{0}」不在確定唯讀的指令裡", name)


def _plain(name, args):
    if name == "rg" and any(a == "--pre" or a.startswith("--pre=") for a in args):
        return False, tr("rg --pre 會執行指令")
    if name == "tree" and any(a == "-o" for a in args):
        return False, tr("tree -o 會寫檔")
    return True, ""


def _room(args, session):
    for n, arg in enumerate(args):
        if len(arg) > 2 and arg.startswith("--") and ("--user".startswith(arg) or arg == "--" + _user_id()):
            return False, tr("room 指令不能用使用者的身分（--user）")
        if arg == "--session" or arg.startswith("--session="):
            value = arg.split("=", 1)[1] if "=" in arg else (args[n + 1] if n + 1 < len(args) else "")
            if session and value != session:
                return False, tr("room 指令只能用自己的 --session")
    return True, ""


def _user_id():
    return (os.environ.get("ROOMS_USER_ID", "").strip() or "user").lower()


def _sed(args):
    if any(a == "-i" or a.startswith("-i") and not a.startswith("--") or a.startswith("--in-place") for a in args):
        return False, tr("sed -i 會改檔")
    flags = [a for a in args if a.startswith("-")]
    if not any(a in ("-n", "--quiet", "--silent") or re.fullmatch(r"-[a-zA-Z]*n[a-zA-Z]*", a) for a in flags):
        return False, tr("sed 只放行 -n 加印出（例如 sed -n 1,20p）")
    scripts, rest = [], list(args)
    while rest:
        a = rest.pop(0)
        if a in ("-e", "--expression"):
            scripts.append(rest.pop(0) if rest else "")
        elif a.startswith("--expression="):
            scripts.append(a.split("=", 1)[1])
        elif a in ("-f", "--file") or a.startswith("--file="):
            return False, tr("sed -f 的指令檔看不到內容")
        elif not a.startswith("-") and not scripts:
            scripts.append(a)
            break
    for script in scripts:
        if not all(SED_PRINT.fullmatch(part) for part in script.split(";") if part.strip()):
            return False, tr("sed 只放行印出幾行（p）的寫法")
    return bool(scripts), "" if scripts else tr("sed 沒有指令")


def _git(args):
    rest = list(args)
    while rest and rest[0].startswith("-"):
        opt = rest.pop(0)
        if opt in ("-C", "-c", "--git-dir", "--work-tree") and rest:
            if opt == "-c":
                return False, tr("git -c 可以改設定、帶入會執行的指令")
            rest.pop(0)
    if not rest:
        return True, ""
    sub, more = rest[0], rest[1:]
    if any(a.startswith("--output") or a == "--ext-diff" for a in more):
        return False, tr("git {0} 帶了會寫檔或跑外部程式的參數", sub)
    if sub in GIT_READ:
        return True, ""
    if sub == "branch":
        ok = all(a.startswith("-") and a not in GIT_BRANCH_WRITE for a in more) or (more[:1] in (["--list"], ["-l"]))
        return (True, "") if ok else (False, tr("git branch 帶參數會建、刪、改分支"))
    if sub in ("tag", "remote", "stash", "worktree", "config", "reflog"):
        reads = {"tag": ({"-l", "--list"}, True), "remote": ({"-v", "--verbose", "show", "get-url"}, True),
                 "stash": ({"list", "show"}, False), "worktree": ({"list"}, False),
                 "config": ({"--get", "--get-all", "--get-regexp", "--list", "-l"}, False),
                 "reflog": ({"show"}, True)}[sub]
        allowed, bare_ok = reads
        if not more:
            return (True, "") if bare_ok else (False, tr("git {0} 不帶參數會改東西", sub))
        return (True, "") if more[0] in allowed else (False, tr("git {0} {1} 不是唯讀", sub, more[0]))
    return False, tr("git {0} 不是確定唯讀的 git 指令", sub)


CURL_WRITE_LONG = ("--data", "--form", "--upload-file", "--output", "--remote-name", "--cookie-jar", "--dump-header",
                   "--json", "--config", "--trace", "--libcurl", "--output-dir", "--create-dirs", "--stderr")


def _curl(args):
    n = 0
    while n < len(args):
        a = args[n]
        if a in ("-X", "--request") or a.startswith("--request="):
            method = a.split("=", 1)[1] if "=" in a else (args[n + 1] if n + 1 < len(args) else "")
            if method.upper() not in ("GET", "HEAD"):
                return False, tr("curl 只放行 GET（這裡是 {0}）", method or tr('沒寫'))
            n += 2 if "=" not in a else 1
            continue
        if a.startswith("--"):
            if a.startswith(CURL_WRITE_LONG):
                return False, tr("curl {0} 會送資料或寫檔", a.split('=')[0])
        elif a.startswith("-") and len(a) > 1:
            cluster = a[1:]
            bad = set(cluster) & set("dFToOcDKX")
            if "X" in cluster and cluster.endswith("X") and n + 1 < len(args) and args[n + 1].upper() in ("GET", "HEAD") \
                    and not (bad - {"X"}):
                n += 2
                continue
            if bad:
                return False, tr("curl -{0} 會送資料或寫檔", sorted(bad)[0])
        n += 1
    return True, ""


def _xargs(args, session):
    takes = {"-n", "-I", "-d", "-P", "-L", "-s", "-E", "-a", "--max-args", "--delimiter", "--max-procs", "--replace"}
    rest = list(args)
    while rest and rest[0].startswith("-"):
        opt = rest.pop(0)
        if opt in takes and rest:
            rest.pop(0)
    return _simple(rest, session) if rest else (True, "")
