"""直接用 pytest 跑時也先清環境（tests/run.py 自己會清）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from clean_env import clean  # noqa: E402

clean(os.environ)
