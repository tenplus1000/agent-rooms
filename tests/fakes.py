"""幾個測試共用的假程序。"""
import io
import json
from unittest import mock


def claude_proc(out, code=0, rows=()):
    """假的 `claude -p`（stream-json 進、stream-json 出）：印 rows 和一個結果就結束，可以重複開。最後一次開頭送進去的用 first_text 讀。"""
    proc = mock.Mock(returncode=code, pid=1)
    proc.stdin.lines = []
    proc.stdin.write.side_effect = proc.stdin.lines.append
    proc.stdout, proc.stderr = [json.dumps(r, ensure_ascii=False) + "\n" for r in (*rows, out)], io.StringIO("")
    return proc


def first_text(proc):
    return json.loads(proc.stdin.lines[-1])["message"]["content"]
