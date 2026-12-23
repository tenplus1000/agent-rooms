"""幾個測試共用的假程序。"""
import io
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest import mock


def notified_by(test, core, listen, trigger):
    """等 listen 確實進入等待才做 trigger，驗證是通知叫醒它，逾時醒來不算。"""
    waiting, woke = threading.Event(), []
    wait = core.cond.wait

    def observe(timeout):
        waiting.set()                  # 還拿著 cond 的鎖，trigger 要等到 wait 放鎖才能通知
        woke.append(wait(timeout))
        return woke[-1]

    with mock.patch.object(core.cond, "wait", observe), ThreadPoolExecutor(1) as pool:
        result = pool.submit(listen)
        test.assertTrue(waiting.wait(10), "沒有進入等待")
        trigger()
        got = result.result()
    test.assertEqual(woke, [True], "應由這次通知直接叫醒")
    return got


def claude_proc(out, code=0, rows=()):
    """假的 `claude -p`（stream-json 進、stream-json 出）：印 rows 和一個結果就結束，可以重複開。最後一次開頭送進去的用 first_text 讀。"""
    proc = mock.Mock(returncode=code, pid=1)
    proc.stdin.lines = []
    proc.stdin.write.side_effect = proc.stdin.lines.append
    proc.stdout, proc.stderr = [json.dumps(r, ensure_ascii=False) + "\n" for r in (*rows, out)], io.StringIO("")
    return proc


def first_text(proc):
    return json.loads(proc.stdin.lines[-1])["message"]["content"]


class FakeOpenRouter:
    """假的 OpenRouter GET /api/v1/key：rows 是 {key: data}，沒列的回 401。只聽本機。"""

    def __init__(self, rows=None):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.rows, self.asked, fake = dict(rows or {}), [], self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                key = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
                fake.asked.append((self.path, key))
                row = fake.rows.get(key)
                body = json.dumps({"data": row} if row is not None else {"error": {"code": 401, "message": "no"}}).encode()
                self.send_response(200 if row is not None else 401)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
