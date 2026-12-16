import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from rooms import titles
from tests.platforms import covers, simulate


def write_claude(home, sid, rows, project="-h-p"):
    folder = Path(home) / "projects" / project
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / f"{sid}.jsonl", "a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def write_codex(home, rows):
    con = sqlite3.connect(os.path.join(home, "state_5.sqlite"))
    con.execute("create table if not exists threads (id text, name text, cwd text, title text)")
    con.executemany("insert into threads values (?, ?, ?, ?)", rows)
    con.commit()
    con.close()


class ClaudeTitles(unittest.TestCase):
    def setUp(self):
        titles._seen.clear()
        self.home = tempfile.mkdtemp()

    def test_own_name_beats_desktop_name_beats_automatic_title_and_new_lines_are_picked_up(self):
        write_claude(self.home, "s-1", [{"type": "user", "cwd": "/h/agent-rooms"},
                                         {"type": "ai-title", "aiTitle": "舊標題"}, {"type": "ai-title", "aiTitle": "新標題"}])
        self.assertEqual(titles.claude(["s-1"], [self.home]), {"s-1": ("新標題", "/h/agent-rooms")})
        write_claude(self.home, "s-1", [{"type": "agent-name", "agentName": "桌面版名字"}])
        self.assertEqual(titles.claude(["s-1"], [self.home])["s-1"][0], "桌面版名字")
        write_claude(self.home, "s-1", [{"type": "custom-title", "customTitle": "我取的"}, {"type": "ai-title", "aiTitle": "更新"}])
        self.assertEqual(titles.claude(["s-1"], [self.home])["s-1"][0], "我取的")

    def test_a_half_written_last_line_waits(self):
        folder = Path(self.home) / "projects" / "p"
        folder.mkdir(parents=True)
        (folder / "s-2.jsonl").write_text('{"type": "ai-title", "aiTitle": "完整"}\n{"type": "ai-title", "aiT')
        self.assertEqual(titles.claude(["s-2"], [self.home])["s-2"][0], "完整")
        with open(folder / "s-2.jsonl", "a") as fh:
            fh.write('itle": "後來寫完"}\n')
        self.assertEqual(titles.claude(["s-2"], [self.home])["s-2"][0], "後來寫完")


class CodexTitles(unittest.TestCase):
    def test_reads_the_thread_name_from_the_state_database(self):
        home = tempfile.mkdtemp()
        write_codex(home, [("t-1", "聆聽並辨識歌詞", "/h/music-app", "你可以聽音檔嗎"), ("t-2", None, "/h", "x")])
        self.assertEqual(titles.codex(["t-1", "t-2"], [home]), {"t-1": ("聆聽並辨識歌詞", "/h/music-app"),
                                                                "t-2": ("", "/h")})


class WhereToLook(unittest.TestCase):
    """macOS、Linux 只看家目錄的帳號；WSL 另外看 Windows 桌面版的 .claude、.codex。"""
    def setUp(self):
        self.win = Path(tempfile.mkdtemp())
        (self.win / ".claude").mkdir()
        (self.win / ".codex").mkdir()

    @covers("rooms.titles.claude_dirs", "rooms.titles.codex_dirs", os=("darwin", "linux"))
    def test_mac_and_linux_use_the_accounts_given(self):
        for name in ("darwin", "linux"):
            with simulate(name), mock.patch.object(titles.paths, "windows_home", return_value=self.win):
                self.assertEqual(titles.claude_dirs(["/h/.claude"]), ["/h/.claude"])
                self.assertEqual(titles.codex_dirs(["/h/.codex"]), ["/h/.codex"])

    @covers("rooms.titles.claude_dirs", "rooms.titles.codex_dirs", os="wsl")
    def test_wsl_adds_the_windows_desktop_apps(self):
        with simulate("wsl"), mock.patch.object(titles.paths, "windows_home", return_value=self.win):
            self.assertEqual(titles.claude_dirs(["/h/.claude"]), ["/h/.claude", str(self.win / ".claude")])
            self.assertEqual(titles.codex_dirs(["/h/.codex"]), ["/h/.codex", str(self.win / ".codex")])


if __name__ == "__main__":
    unittest.main()
