import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from rooms import dispatch


def write_turn(home, session, used, model="claude-opus-4-1"):
    d = Path(home) / "projects" / "-work"
    d.mkdir(parents=True, exist_ok=True)
    row = {"type": "assistant", "message": {"model": model, "usage": {"input_tokens": 10, "cache_read_input_tokens": used - 10}}}
    (d / f"{session}.jsonl").write_text(json.dumps(row) + "\n")


class ContextUsedTest(unittest.TestCase):
    """Claude 成員的上下文用量：分母照帳號 settings.json 的 autoCompactWindow → 模型名帶 [1m] → 20 萬，也可以設成固定。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "main"
        self.other = Path(self._tmp.name) / "other"
        for h in (self.home, self.other):
            h.mkdir()
        patches = [mock.patch.object(dispatch, "CLAUDE_HOME", str(self.home)),
                   mock.patch.object(dispatch, "CLAUDE_NAMES", {"main": str(self.home), "other": str(self.other)}),
                   mock.patch.object(dispatch, "CLAUDE_CONTEXT", None),
                   mock.patch.object(dispatch, "CONTEXT_WARN", 70)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._tmp.cleanup)

    def test_account_compact_window_is_the_denominator(self):
        (self.home / "settings.json").write_text(json.dumps({"autoCompactWindow": 1000000}))
        write_turn(self.home, "s-1", 144000)
        use = dispatch.context_usage("s-1", "claude")
        self.assertEqual((round(use["pct"]), use["window"]), (14, 1000000))

    def test_each_account_uses_its_own_settings(self):
        (self.home / "settings.json").write_text(json.dumps({"autoCompactWindow": 1000000}))
        (self.other / "settings.json").write_text(json.dumps({"autoCompactWindow": 400000}))
        write_turn(self.other, "s-2", 144000)
        self.assertEqual(dispatch.context_usage("s-2", "claude")["window"], 400000)

    def test_fixed_denominator_ignores_account_settings(self):
        (self.home / "settings.json").write_text(json.dumps({"autoCompactWindow": 1000000}))
        write_turn(self.home, "s-1", 144000)
        cfg = dispatch.context_config({"mode": "fixed", "window": 200000})
        self.assertEqual(round(dispatch.context_used("s-1", "claude", cfg)), 72)

    def test_model_table_is_not_guessed(self):
        # 只認 [1m]；claude-opus-5-5 這類型號沒有實測依據（同版同型號 /context 會一次 40 萬、一次 100 萬），退回 20 萬
        for model, window in (("claude-opus-5-5", 200000), ("claude-sonnet-5-5", 200000), ("claude-fable-5-2", 200000),
                              ("claude-opus-5-5[1m]", 1000000), ("some-model", 200000)):
            write_turn(self.home, "s-m", 144000, model)
            self.assertEqual(dispatch.context_usage("s-m", "claude")["window"], window, model)
        self.assertFalse(hasattr(dispatch, "MODEL_WINDOWS"))

    def test_usage_past_the_window_means_the_window_is_at_least_1m(self):
        write_turn(self.home, "s-big", 520000, "claude-opus-5-5")
        self.assertEqual(dispatch.context_usage("s-big", "claude")["window"], 1000000)

    def test_env_defaults_apply_only_when_core_has_nothing(self):
        with mock.patch.object(dispatch, "CLAUDE_CONTEXT", 300000), mock.patch.object(dispatch, "CONTEXT_WARN", 55):
            self.assertEqual(dispatch.context_config(), {"mode": "fixed", "window": 300000, "warn": 55})
            self.assertEqual(dispatch.context_config({"mode": "auto", "warn": 90}), {"mode": "auto", "window": 300000, "warn": 90})
        self.assertEqual(dispatch.context_config(), {"mode": "auto", "window": 200000, "warn": 70})

    def test_scan_alerts_only_past_the_warn_threshold_with_numbers(self):
        members = Path(self._tmp.name) / "members"
        members.mkdir()
        for sid in ("s-1", "s-2"):
            (members / f"{sid}.json").write_text("{}")
            write_turn(self.home, sid, 144000)
        sent = []

        def fake_call(method, path, **p):
            if path == "/api/settings/context":
                return {"mode": "fixed", "window": 200000, "warn": warn}
            if path == "/api/overview":
                return {"agents": [{"session": "s-1", "room_id": "R1"}]}
            sent.append(p)
            return {}

        with mock.patch.object(dispatch, "CLAUDE_MEMBERS", str(members)), mock.patch.object(dispatch, "CODEX_MEMBERS", str(members / "x")), \
                mock.patch.object(dispatch, "call", fake_call), mock.patch.object(dispatch, "log"):
            warn = 80
            dispatch.context_scan()
            self.assertEqual(sent, [])                       # 72% < 80%
            warn = 70
            dispatch.context_scan()
        self.assertEqual([(p["percent"], p["used"], p["window"]) for p in sent], [(72, 144000, 200000)])

    def test_alert_text_shows_used_and_window(self):
        from rooms import core
        self.assertEqual(core._tokens_wan(144000), "14.4 萬")
        self.assertEqual(core._tokens_wan(200000), "20 萬")
        self.assertEqual(core._tokens_wan(1000000), "100 萬")


if __name__ == "__main__":
    unittest.main()
