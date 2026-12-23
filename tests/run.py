"""單元測試分幾個程序同時跑（只用 Python 內建的東西）。跟 python3 -m unittest discover -s tests 是同一批測試。

  python3 tests/run.py                       全部，預設幾個程序看 CPU 和現在剩的記憶體
  python3 tests/run.py test_dm test_plan     只跑這幾個檔
  python3 tests/run.py -j 1                  一個一個跑

每個檔各開一個新的 Python，彼此不共用記憶體、環境變數。另外加上兩支不在 tests/ 的（SCRIPTS）。
"""
import argparse, concurrent.futures, glob, os, re, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from clean_env import clean  # noqa: E402

EACH_MB = 80               # 一份連它開的核心、子程式大約用多少（實測 6 份同時跑整組最多 264 MB，留一倍）
SLOW = ("test_ui_cleanup", "test_ptyshell")      # 測試少但每個都久的：先開始，免得最後剩它一個
SCRIPTS = ("adapters/codex_cli/test_cli.py", "adapters/mcp/test_mcp.py")


def free_mb():
    try:
        with open("/proc/meminfo") as fh:
            return next(int(line.split()[1]) // 1024 for line in fh if line.startswith("MemAvailable"))
    except (OSError, StopIteration):
        return None                                    # macOS 沒有 /proc：只看 CPU


def default_jobs():
    jobs, free = max(1, min(6, (os.cpu_count() or 2) - 2)), free_mb()
    return jobs if free is None else max(1, min(jobs, (free - 1000) // EACH_MB))        # 留 1 GB 給別的程式


def units(names):
    """(名字, 指令) 的清單，久的在前面。"""
    paths = glob.glob(os.path.join(HERE, "test_*.py"))
    # 檔越大測試越多；測試少但每個都久的另外列
    paths.sort(key=lambda p: (os.path.basename(p)[:-3] not in SLOW, -os.path.getsize(p)))
    found = [(os.path.basename(p)[:-3], [sys.executable, "-m", "unittest", "tests." + os.path.basename(p)[:-3]]) for p in paths]
    found += [(os.path.basename(s)[:-3], [sys.executable, os.path.join(ROOT, s)]) for s in SCRIPTS]
    return [u for u in found if not names or u[0] in names]


def run(command):
    # 當成 tests 套件的一員匯入：tests/__init__.py 先把語言定成中文
    env = dict(clean(dict(os.environ)), PYTHONPATH=ROOT, PYTHONIOENCODING="utf-8")
    began = time.monotonic()
    done = subprocess.run(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return done.returncode, done.stdout.decode("utf-8", "replace"), time.monotonic() - began


def main():
    parse = argparse.ArgumentParser(description="單元測試分幾個程序同時跑")
    parse.add_argument("names", nargs="*", help="只跑這幾個檔（test_dm 或 tests/test_dm.py）")
    parse.add_argument("-j", "--jobs", type=int, default=0, help="同時幾個程序（預設看 CPU 和記憶體）")
    parse.add_argument("--times", action="store_true", help="最後列出每一份花多久")
    args = parse.parse_args()
    names = {os.path.basename(n).removesuffix(".py") for n in args.names}
    todo = units(names)
    missing = names - {name for name, _ in todo}
    if missing:
        sys.exit("找不到：" + "、".join(sorted(missing)))
    jobs = args.jobs or default_jobs()
    print(f"{len(todo)} 份，同時 {jobs} 份", flush=True)
    began, ran, skipped, bad, times = time.monotonic(), 0, 0, [], []
    with concurrent.futures.ThreadPoolExecutor(jobs) as pool:
        waiting = {pool.submit(run, command): name for name, command in todo}
        for job in concurrent.futures.as_completed(waiting):
            name, (code, text, took) = waiting[job], job.result()
            count = re.search(r"^Ran (\d+) tests? in", text, re.M)
            ran += int(count[1]) if count else 1
            skip = re.search(r"skipped=(\d+)", text)
            skipped += int(skip[1]) if skip else 0
            times.append((took, name))
            if code or count and not int(count[1]):    # 一個測試都沒跑到也算錯：多半是名字對不上
                bad.append(name)
                print(f"\n✗ {name}（{took:.1f} 秒）\n{text}", flush=True)
    if args.times:
        print("\n".join(f"{took:6.1f} 秒  {name}" for took, name in sorted(times, reverse=True)))
    print(f"\n跑了 {ran} 個測試、跳過 {skipped} 個，{time.monotonic() - began:.0f} 秒；"
          + ("沒過：" + "、".join(sorted(bad)) if bad else "全部通過"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
