"""成員的獨立程式碼副本（git worktree）：開成員時指定 --worktree 才有，做完由負責人 `room merge` 合回主線、清掉。

這裡只碰 git 和本機的紀錄，不跟核心說話
（核心可能跑在容器裡，看不到這些資料夾）。

  <ROOT>/<repo 名>-<成員名>-<短碼>/   副本；分支是 room-<成員名>-<短碼>
  <ROOT>/records/<session>.json      這個成員的副本在哪、從哪條分支分出來、清掉了沒

合回去的順序：先在副本裡試合（衝突就還原、列出檔案），做出合併好的 commit，主工作樹只做一次 fast-forward。
主工作樹從頭到尾不 add、不 commit、不 stash，別人還沒 commit 的改動（含已經 add 的）進不了這次合併。
"""

import json
import os
import re
import subprocess
import time
import unicodedata
import uuid

from rooms import paths
from rooms.i18n import tr

ROOT = os.path.abspath(os.path.expanduser(os.environ.get("ROOMS_WORKTREES", "").strip() or "~/.local/state/agent-rooms/worktrees"))
# 重跑就會再有的快取：留在副本裡也不用問。其他沒進版控的檔（例如產出的資料）刪了就沒了，要負責人點頭才清
CACHES = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules"}


class Stopped(RuntimeError):
    """合不回去、停下來了（主線和副本都是原樣）。files：是哪些檔。"""

    def __init__(self, text, files=()):
        super().__init__(text)
        self.files = list(files)


# ── git ───────────────────────────────────────────────

def _run(cwd, *args):
    """跑一個 git 指令，回 CompletedProcess。

    GIT_* 不帶進去：從 git hook 裡叫房間指令時，GIT_DIR 會讓這裡動到別的 repo。autoStash 關掉：
    使用者設了的話，合併會先把主工作樹上別人的改動收起來再放回去。"""
    git = paths.find_bin("git")
    if not git:
        raise RuntimeError(tr("這台找不到 git，不能開獨立副本"))
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))}
    env.update(LC_ALL="C", GIT_TERMINAL_PROMPT="0")
    return subprocess.run([git, "-c", "merge.autoStash=false", *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, encoding="utf-8", errors="replace")


def _git(cwd, *args):
    """跑一個 git 指令，失敗就丟 RuntimeError（附 git 說的原因）；回輸出。"""
    done = _run(cwd, *args)
    if done.returncode:
        raise RuntimeError(tr("git {0} 失敗：{1}", args[0], (done.stderr or done.stdout).strip()[-600:]))
    return done.stdout


def _one(cwd, *args):
    return _git(cwd, *args).strip("\n")


def _split(text):
    return [x for x in text.split("\0") if x]


def _branch(cwd):
    """現在在哪條分支；沒有在分支上（detached）回空字串。"""
    return _run(cwd, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip("\n")


def _dirty(cwd):
    """還沒 commit 的檔（改過的、add 過的、沒進版控的），不含被忽略的。"""
    rows = _split(_git(cwd, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all"))
    return sorted({r[3:] for r in rows})


def _ignored(cwd):
    """被 .gitignore 擋掉、又不是快取的檔或資料夾：清掉副本就沒了的東西。"""
    rows = _split(_git(cwd, "status", "--porcelain=v1", "-z", "--no-renames", "--ignored", "--untracked-files=normal"))
    return sorted(r[3:] for r in rows if r.startswith("!! ") and not r.endswith(".pyc") and not CACHES & set(r[3:].split("/")))


def names(files, most=12):
    """檔名列給人看：太多就只列前面的。"""
    files = list(files)
    text = tr("、").join(files[:most])
    return text + (tr("…等 {0} 個", len(files)) if len(files) > most else "")


# ── 紀錄 ──────────────────────────────────────────────

def _record_path(session):
    return os.path.join(ROOT, "records", os.path.basename(session) + ".json")


def record(session):
    """這個成員的副本紀錄；沒有用 --worktree 開的回 None。"""
    try:
        with open(_record_path(session), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def save(rec):
    path = _record_path(rec["session"])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    part = f"{path}.{uuid.uuid4().hex[:6]}.tmp"
    with open(part, "w", encoding="utf-8") as fh:
        json.dump(rec, fh, ensure_ascii=False, indent=1)
    os.replace(part, path)
    return rec


def update(session, **fields):
    """只改這幾項：先重讀再寫，不拿舊的整份蓋過別人剛寫的（例如剛清掉）。"""
    rec = record(session)
    return save(dict(rec, **fields)) if rec else None


def active():
    """還在的副本（清掉的不算）。"""
    try:
        found = sorted(os.listdir(os.path.join(ROOT, "records")))
    except OSError:
        return []
    recs = [record(f[:-5]) for f in found if f.endswith(".json")]
    return [r for r in recs if r and not r.get("cleaned")]


# ── 開 ────────────────────────────────────────────────

def _slug(name):
    """成員名字變成檔名和分支名都能用的樣子（中文照留；macOS 和 Linux 的 Unicode 寫法統一成 NFC）。"""
    return re.sub(r"[^\w-]+", "-", unicodedata.normalize("NFC", name)).strip("-_")[:40] or "member"


def _add(rec):
    """照紀錄從主工作樹現在的 commit 開一份副本，開在新分支上；記下從哪裡分出來。"""
    os.makedirs(ROOT, exist_ok=True)
    rec["base_branch"] = _branch(rec["repo"])
    rec["base"] = _one(rec["repo"], "rev-parse", "--verify", "HEAD")
    _git(rec["repo"], "worktree", "add", "-b", rec["branch"], rec["path"], rec["base"])
    rec["cleaned"] = None
    return rec


def create(cwd, name):
    """從 cwd 所在的 repo 開一份副本，回紀錄（還沒綁成員：開出對話後填 session 再 save）。

    成員的工作資料夾是 rec["cwd"]：cwd 在 repo 的子資料夾時，是副本裡同一個子資料夾。"""
    found = _run(cwd, "rev-parse", "--show-toplevel")
    if found.returncode or not found.stdout.strip():
        why = found.stderr.strip()
        if "not a git repository" in why or "must be run in a work tree" in why or not why:
            raise RuntimeError(tr("{0} 不是 git repo，開不了獨立副本：拿掉 --worktree，或用 --cwd 指定一個 git repo", cwd))
        raise RuntimeError(tr("git {0} 失敗：{1}", "rev-parse", why[-600:]))
    repo = found.stdout.rstrip("\n")
    prefix = _one(cwd, "rev-parse", "--show-prefix").rstrip("/")
    if _run(repo, "rev-parse", "--verify", "-q", "HEAD").returncode:
        raise RuntimeError(tr("{0} 還沒有任何 commit，開不了獨立副本：先 commit 一次", repo))
    if prefix and _run(repo, "cat-file", "-e", f"HEAD:{prefix}").returncode:
        raise RuntimeError(tr("{0} 沒有進版控，副本裡不會有這個資料夾：先 commit 它，或用 --cwd 指定別的資料夾", prefix))
    here, top = os.path.realpath(ROOT), os.path.realpath(repo)
    if here == top or here.startswith(top.rstrip(os.sep) + os.sep):
        raise RuntimeError(tr("放副本的資料夾 {0} 在這個 repo 裡面：用環境變數 ROOMS_WORKTREES 指到 repo 外面", ROOT))
    tag = f"{_slug(name)}-{uuid.uuid4().hex[:6]}"
    path = os.path.join(ROOT, f"{_slug(os.path.basename(repo))}-{tag}")
    return _add({"name": name, "repo": repo, "path": path, "branch": f"room-{tag}",
                 "cwd": os.path.join(path, *prefix.split("/")) if prefix else path, "at": time.time()})


def opened_note(rec):
    """開好後給負責人看的一句：副本在哪、主工作樹上還沒 commit 的東西副本裡沒有。"""
    text = tr("獨立副本：{0}（分支 {1}，從 {2} 分出來）；做完用 room merge {3} 合回來",
              rec["path"], rec["branch"], rec["base_branch"] or rec["base"][:8], rec["name"])
    dirty = _dirty(rec["repo"])
    if dirty:
        text += tr("。⚠ 主工作樹有 {0} 個檔還沒 commit，副本裡看不到這些改動：{1}", len(dirty), names(dirty))
    return text


def ready(session):
    """要在這個成員的資料夾裡跑一輪、開視窗之前叫：副本清掉後又被叫回來的，在原本的位置重開一份。

    位置要一樣：Claude 照工作資料夾找對話紀錄，換了地方就接不回去。沒有副本的成員什麼都不做。"""
    rec = record(session)
    if not rec or os.path.isdir(rec["path"]):
        return
    if not os.path.isdir(rec["repo"]):
        raise RuntimeError(tr("它的獨立副本清掉了，原本的 repo {0} 也不在，開不回來", rec["repo"]))
    if rec.get("cleaned"):
        _add(rec)
    else:                                   # 資料夾被別人刪了，分支還在：照分支放回來
        _git(rec["repo"], "worktree", "add", "-f", rec["path"], rec["branch"])
    rec.pop("told", None)
    save(rec)


# ── 還有什麼沒合 ──────────────────────────────────────

def pending(rec):
    """{"commits": 還沒合進主線的 commit 數, "files": 還沒 commit 的檔}。"""
    here = os.path.isdir(rec["path"])
    tips = [f"refs/heads/{rec['branch']}"] + ([_one(rec["path"], "rev-parse", "HEAD")] if here else [])
    base = f"refs/heads/{rec['base_branch']}" if rec["base_branch"] else _one(rec["repo"], "rev-parse", "HEAD")
    return {"commits": int(_one(rec["repo"], "rev-list", "--count", *tips, "--not", base)),
            "files": _dirty(rec["path"]) if here else []}


def taken_key(agent):
    """這個成員被收了沒：下線、或不在任何房間。回這一次的代號（同一次只提醒一遍），沒被收回空字串。"""
    off = agent.get("off")
    return f"off:{off.get('at')}" if off else "" if agent.get("room_id") else "out"


# ── 合回去、清掉 ──────────────────────────────────────

def _remove(rec, force=False):
    _git(rec["repo"], "worktree", "remove", *(["--force"] if force else []), rec["path"])
    _git(rec["repo"], "branch", "-D", rec["branch"])
    rec["cleaned"] = time.time()
    save(rec)


def _join(rec, ours, theirs, message):
    """主線往前走過了：在副本裡試合，回合併好的 commit（還沒有任何分支指到它），副本還原成原樣。"""
    copy = rec["path"]
    done = _run(copy, "merge", "--no-ff", "--no-commit", ours)
    clash = _split(_git(copy, "diff", "--name-only", "--diff-filter=U", "-z"))
    tree = "" if done.returncode else _one(copy, "write-tree")
    if not _run(copy, "rev-parse", "--verify", "-q", "MERGE_HEAD").returncode:
        _git(copy, "merge", "--abort")
    if clash:
        raise Stopped(tr("跟主線衝突，停下來了（主線和副本都沒動）。衝突的檔：{0}。"
                         "請 {1} 在副本裡 git merge {2}、解完衝突並 commit，再合一次", names(clash, 50), rec["name"],
                         rec["base_branch"] or ours), clash)
    if not tree:
        raise Stopped(tr("合不起來，停下來了（主線沒動）：{0}", (done.stderr or done.stdout).strip()[-600:]))
    # 自己做 commit，不用副本裡 merge 出來的那個：主線要是第一個上一代，log --first-parent 才照主線走
    return _one(copy, "commit-tree", tree, "-p", ours, "-p", theirs, "-m",
                message or "Merge " + _one(copy, "log", "-1", "--format=%s", theirs))


def merge(rec, message=None):
    """把副本上的 commit 合回主工作樹，再清掉副本和分支。合不了就丟 Stopped，主線和副本都是原樣。

    回 {"commits", "files", "head", "kept"}；kept：合好了但副本先留著的原因（裡面有沒進版控的檔）。"""
    repo, copy = rec["repo"], rec["path"]
    if not os.path.isdir(copy):
        raise Stopped(tr("副本的資料夾不見了：{0}（分支 {1} 還在，commit 沒有掉）", copy, rec["branch"]))
    if _branch(copy) != rec["branch"]:
        raise Stopped(tr("副本現在不在分支 {0} 上（在 {1}）：請 {2} 切回去、把要交的 commit 放在那條分支上再合",
                         rec["branch"], _branch(copy) or _one(copy, "rev-parse", "--short", "HEAD"), rec["name"]))
    if _branch(repo) != rec["base_branch"]:
        raise Stopped(tr("主工作樹 {0} 現在在 {1}，副本是從 {2} 分出來的：先切回去再合", repo,
                         _branch(repo) or "detached HEAD", rec["base_branch"] or "detached HEAD"))
    loose = _dirty(copy)
    if loose:
        raise Stopped(tr("副本裡還有沒 commit 的檔，請 {0} 先 commit：{1}", rec["name"], names(loose, 50)), loose)
    ours, theirs = _one(repo, "rev-parse", "HEAD"), _one(copy, "rev-parse", "HEAD")
    count = int(_one(copy, "rev-list", "--count", f"{ours}..{theirs}"))
    files = []
    if count:
        ahead = not _run(copy, "merge-base", "--is-ancestor", ours, theirs).returncode
        head = theirs if ahead else _join(rec, ours, theirs, message)
        files = _split(_git(copy, "diff", "--name-only", "--no-renames", "-z", ours, head))
        held = sorted(set(files) & set(_dirty(repo)))
        if held:
            raise Stopped(tr("主工作樹上有還沒 commit 的改動，碰到同樣的檔，停下來了（主線和副本都沒動）：{0}。"
                             "先把這些檔的改動 commit 好再合", names(held, 50)), held)
        # 只准往前走：這段時間主線又多了 commit、或會蓋掉沒進版控的檔（含被忽略的），git 會拒絕，主線不變
        done = _run(repo, "merge", "--ff-only", "--no-overwrite-ignore", "-q", head)
        if done.returncode or _one(repo, "rev-parse", "HEAD") != head:
            raise Stopped(tr("主線沒有接上，停下來了：{0}", (done.stderr or done.stdout).strip()[-600:]))
    got = {"commits": count, "files": files, "head": _one(repo, "rev-parse", "HEAD"), "kept": ""}
    left = _ignored(copy)
    if left:
        got["kept"] = tr("副本先留著：裡面有沒進版控的檔，清掉就沒了（{0}）。要的先拿走，再用 room merge {1} --discard 清掉",
                         names(left), rec["name"])
        return got
    try:
        _remove(rec)
    except RuntimeError as error:                # 合好了，只是清不掉（例如剛好又寫了檔）：照實說，不強制刪
        got["kept"] = tr("合好了，但副本沒清掉：{0}", error)
    return got


def discard(rec):
    """不合了，整份丟掉（負責人明講才做）。回丟掉了什麼；head 是分支最後的 commit，git 回收前還撈得回來。"""
    lost = pending(rec)
    head = _one(rec["repo"], "rev-parse", f"refs/heads/{rec['branch']}")
    if not os.path.isdir(rec["path"]):
        _git(rec["repo"], "worktree", "prune")
        _git(rec["repo"], "branch", "-D", rec["branch"])
        rec["cleaned"] = time.time()
        save(rec)
    else:
        _remove(rec, force=True)
    return {"discarded_commits": lost["commits"], "discarded_files": lost["files"], "head": head}


def undo(rec):
    """開成員中途失敗：剛開的副本還沒有人用過，收掉。收不掉不蓋過原本的錯誤。"""
    try:
        _git(rec["repo"], "worktree", "remove", "--force", rec["path"])
        _git(rec["repo"], "branch", "-D", rec["branch"])
        if rec.get("session"):
            os.remove(_record_path(rec["session"]))
    except (OSError, RuntimeError):
        pass
