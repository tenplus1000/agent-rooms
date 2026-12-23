"""從測試核心自己的啟動紀錄取得已綁定的埠。"""
import re
import time


def wait_ports(process, log, timeout=30):
    # 遠端入口（若有）先開，本機入口這一行出現時兩個埠都已經在聽。
    deadline = time.monotonic() + timeout
    while True:
        text = log.read_text(encoding="utf-8", errors="replace")
        if process.poll() is not None:
            raise RuntimeError(f"測試核心啟動失敗（{process.returncode}）\n{text}")
        local = re.search(r"^agent-rooms core on http://127\.0\.0\.1:(\d+) ", text, re.M)
        if local:
            remote = re.search(r"^agent-rooms remote entry \(key required\) on http://127\.0\.0\.1:(\d+)$", text, re.M)
            return int(local[1]), int(remote[1]) if remote else None
        if time.monotonic() >= deadline:
            raise TimeoutError(f"等不到測試核心回報埠號\n{text}")
        time.sleep(0.05)
