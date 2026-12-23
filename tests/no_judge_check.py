"""用假供應商金鑰跑全套和兩支獨立的 adapter 測試。對外 HTTP(S) 只到本機代理，任何嘗試都算失敗。

  python3 tests/no_judge_check.py -j 2

不能只看測試結束碼：判官連線失敗時會退回平常的叫醒規則，測試仍可能全過。
"""
import argparse
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from clean_env import clean
from run import ROOT, SCRIPTS


class Reject(BaseHTTPRequestHandler):
    def reject(self):
        self.server.attempts.append(self.command)  # 只記次數和方法，不記網址、內容或金鑰
        self.send_error(403)

    do_CONNECT = do_POST = do_GET = reject

    def log_message(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-j", "--jobs", type=int, default=2)
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", 0), Reject) as proxy:
        proxy.attempts = []
        url = f"http://127.0.0.1:{proxy.server_port}"
        env = dict(clean(dict(os.environ)), OPENROUTER_API_KEY="fake-test-only")
        # 判官用 urllib。連本機假服務照舊，外部 HTTPS 在 CONNECT 就擋下，連子程序也適用。
        for name, value in (("http_proxy", url), ("https_proxy", url), ("no_proxy", "localhost,127.0.0.1,::1")):
            env[name] = env[name.upper()] = value
        worker = threading.Thread(target=proxy.serve_forever)
        worker.start()
        failed = False
        try:
            for command in (["tests/run.py", "-j", str(args.jobs)], *([s] for s in SCRIPTS)):
                print("執行", *command, flush=True)
                if subprocess.run([sys.executable, *command], cwd=ROOT, env=env).returncode:
                    failed = True
        finally:
            proxy.shutdown()
            worker.join()
    print(f"對外 HTTP(S) 連線嘗試 {len(proxy.attempts)} 次", flush=True)
    return int(failed or bool(proxy.attempts))


if __name__ == "__main__":
    sys.exit(main())
