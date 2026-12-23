"""測試比對的是中文原文：不管在哪種語系的電腦上跑，一律先定成中文。英文在 test_i18n.py 測。"""
import os
from tests.clean_env import drop_provider_keys

drop_provider_keys(os.environ)       # 直接用 python -m unittest 也不要拿真的供應商金鑰
os.environ["ROOMS_LANG"] = "zh"
from rooms import i18n  # noqa: E402

i18n.set_lang("zh")
i18n.follow = lambda base: None      # 測試在同一個程序裡呼叫各程式的 main：不要去問這台真的在跑的核心
