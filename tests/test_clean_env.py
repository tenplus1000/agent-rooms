"""即使啟動測試的對話有供應商金鑰，也不能讓暫存核心啟動判官。"""
import os
import unittest
from unittest import mock

from rooms import judge
from tests.clean_env import clean


class TestEnvironment(unittest.TestCase):
    def test_no_background_judge_for_cross_room_posts(self):
        env = clean({"ROOMS_JUDGE_KEY": "fake", "OPENROUTER_API_KEY": "fallback"})
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertFalse(judge.enabled())

    def test_only_test_credentials(self):
        names = ("ROOMS_JUDGE_KEY_FILE", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN",
                 "OPENAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY", "HF_TOKEN", "AWS_SECRET_ACCESS_KEY")
        env = clean(dict.fromkeys(names, "fake") | {"PATH": "/bin", "HOME": "/tmp"})
        self.assertEqual(env, {"PATH": "/bin", "HOME": "/tmp"})
