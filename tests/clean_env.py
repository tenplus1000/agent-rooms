"""測試不吃這台電腦的設定：把開測試的那個對話帶著的房間設定、Claude Code 的身分都拿掉。

房間開的背景成員，環境裡有正在用的核心的整套 ROOMS_*（使用者名字、互相 @ 上限、遠端成員……）、
指向主線程式的 PYTHONPATH、說自己是哪種對話的 CLAUDE_CODE_*；測試照著它們跑，結果就跟在終端機裡跑的不一樣。
"""
import os

DROP = ("ROOMS_", "CLAUDE_CODE_")
KEY_SUFFIXES = ("_API_KEY", "_API_TOKEN", "_AUTH_TOKEN", "_ACCESS_TOKEN", "_BEARER_TOKEN")
KEYS = {"OPENAI_ADMIN_KEY", "HF_TOKEN", "GOOGLE_APPLICATION_CREDENTIALS",
        "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"}


def drop_provider_keys(env):
    # 判官沒有 ROOMS_JUDGE_KEY 時還會讀 OPENROUTER_API_KEY，跨房點名就會在背景連出去、寫紀錄。
    for name in list(env):
        if name.upper().endswith(KEY_SUFFIXES) or name.upper() in KEYS:
            del env[name]


def clean(env):
    """拿掉就地改的那份，也回傳它。測試自己要的設定，由測試自己在這之後設。"""
    drop_provider_keys(env)
    for name in [n for n in env if n.startswith(DROP) or n in ("PYTHONPATH", "CLAUDECODE")]:
        del env[name]
    return env


if __name__ == "__main__":
    print("\n".join(sorted(set(os.environ) - set(clean(dict(os.environ))))))
