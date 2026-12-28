#!/usr/bin/env python3
"""Windows 版 Claude 的 hook 轉進 WSL：把 hook JSON 裡 C:\\… 的路徑換成 /mnt/c/…，再從標準輸入交給真正的指令。

  python3 win_bridge.py <指令> [參數…]      （add-room-hooks.py 會寫進 Windows 的 settings.json，平常不用自己跑）

輸出和結束代碼都是那條指令自己的（Stop hook 靠結束代碼叫醒對話）。JSON 讀不懂或路徑換不了，就原樣交過去。
"""
import json
import subprocess
import sys

PATH_KEYS = ("cwd", "transcript_path", "agent_transcript_path")


def to_wsl(path):
    if not isinstance(path, str) or not (len(path) > 2 and path[1] == ":"):
        return path
    out = subprocess.run(["wslpath", "-u", path], capture_output=True, text=True, timeout=5)
    return out.stdout.strip() or path


def convert(raw):
    try:
        payload = json.loads(raw) if raw.strip() else {}
        for key in PATH_KEYS:
            if key in payload:
                payload[key] = to_wsl(payload[key])
        return json.dumps(payload)      # 非 ASCII 寫成跳脫碼：訊息裡被切一半的表情符號也編得出來
    except (ValueError, TypeError, OSError, subprocess.SubprocessError):
        return raw


def main():
    raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    return subprocess.run(sys.argv[1:], input=convert(raw).encode("utf-8")).returncode


if __name__ == "__main__":
    sys.exit(main())
