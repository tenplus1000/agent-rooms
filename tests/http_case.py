"""用真正的本機 HTTP 入口測一筆小型請求。"""
import http.client
import threading
from contextlib import closing
from http.server import HTTPServer


def request_bytes(handler, method, path, headers, body=None, *, timeout):
    # 一條連線只送一次。先等這一筆處理完，再開始算讀取逾時，避免把排程、存檔時間算進去。
    # 僅用於回應放得進 socket 緩衝區的小請求，串流和大檔必須邊寫邊讀。
    with HTTPServer(("127.0.0.1", 0), handler) as server, \
            closing(http.client.HTTPConnection(*server.server_address, timeout=timeout)) as client:
        client.request(method, path, body, {**headers, "Connection": "close"})
        worker = threading.Thread(target=server.handle_request, daemon=True)
        worker.start()
        worker.join(30)
        if worker.is_alive():
            raise TimeoutError(f"伺服器還沒處理完 {method} {path}")
        with client.getresponse() as response:
            return response.status, response.read()
