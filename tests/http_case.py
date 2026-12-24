"""用真正的本機 HTTP 入口測一筆小型請求。"""
import http.client
import threading
from contextlib import closing
from http.server import HTTPServer, ThreadingHTTPServer


class JoiningServer(ThreadingHTTPServer):
    """server_close() 會等每一條連線處理完。標準的 ThreadingHTTPServer 不等：回應送出後還要寫檔的（通知長連線的紀錄），
    會寫進正在刪的暫存資料夾。客戶端要先關掉，不然會等到連線逾時。"""
    daemon_threads = False


def close_feed(server, core):
    """關掉有通知長連線的入口：它最多 10 秒才看一次連線還在不在，發一則叫醒它，再等它寫完最後一行紀錄。"""
    server.shutdown()
    core.notifications.publish({})
    server.server_close()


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
