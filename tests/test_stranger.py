"""乾淨安裝檢查裡不用開容器就能驗的部分：README 讀得對、少跑一項不算過、匯出的內容沒有不公開的。"""
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.stranger import check, readme

ROOT = Path(__file__).resolve().parents[1]


class Readme(unittest.TestCase):
    def setUp(self):
        self.text = (ROOT / "README.zh-TW.md").read_text(encoding="utf-8")

    def test_every_install_command_is_accounted_for(self):
        plan = readme.plan(self.text)
        self.assertEqual(len(plan), len(readme.STEPS))
        self.assertTrue(all(p["why"] for p in plan if p["how"] == "skip"))
        self.assertIn(readme.CLONE_URL, plan[0]["code"])

    def test_a_new_command_stops_the_check(self):
        extra = self.text.replace("### 5. ", "```bash\nbin/room something-new\n```\n\n### 5. ", 1)
        with self.assertRaisesRegex(readme.Changed, "something-new"):
            readme.plan(extra)

    def test_a_removed_command_stops_the_check(self):
        with self.assertRaises(readme.Changed):
            readme.plan(self.text.replace("```bash\npython3 contrib/add-room-hooks.py\n```", ""))

    def test_a_changed_promise_stops_the_check(self):
        with self.assertRaisesRegex(readme.Changed, "active"):
            readme.plan(self.text.replace("active (running)", "started"))

    def test_links_to_missing_files(self):
        text = "[a](docs/x.md) [b](https://example.org/y) [c](#here) [d](README.md#part) ![e](assets/no.png)"
        self.assertEqual(readme.broken_links(text, lambda p: p == "README.md"), ["assets/no.png", "docs/x.md"])


class Verdict(unittest.TestCase):
    def steps(self, state="pass"):
        return [dict(id=i, title=i, state=state, detail="") for i in check.INSTALL + check.BROWSER]

    def test_all_pass(self):
        self.assertTrue(check.verdict(self.steps()))

    def test_one_missing_failed_or_unreached_is_not_a_pass(self):
        self.assertFalse(check.verdict(self.steps()[:-1]))
        self.assertFalse(check.verdict([]))
        for state in ("fail", "unreached"):
            steps = self.steps()
            steps[3]["state"] = state
            self.assertFalse(check.verdict(steps))

    def test_steps_in_the_browser_script_match(self):
        source = (ROOT / "tests/stranger/browser.py").read_text(encoding="utf-8")
        found = [line.split('("')[1:] for line in source.split("STEPS = (", 1)[1].split("\n)", 1)[0].splitlines()]
        names = [part.split('"')[0] for parts in found for part in parts if ", Visit." in part]
        self.assertEqual(tuple(names), check.BROWSER)

    def test_summary_names_the_reason(self):
        steps = self.steps()
        steps[5].update(state="fail", title="核心起來", detail="沒有\n healthy")
        text = check.summary(dict(passed=False, steps=steps, seconds=1))
        self.assertIn("核心起來：沒有 healthy", text)


class Export(unittest.TestCase):
    def test_only_the_public_part(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            repo = folder / "work"
            for name in ("docs/secret.md", "contrib/docs/kept.md", "README.md"):
                (repo / name).parent.mkdir(parents=True, exist_ok=True)
                (repo / name).write_text(name)
            git = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *a],
                                            check=True, capture_output=True)
            git("init", "-q")
            git("add", "-A")
            git("commit", "-q", "-m", "x")
            (repo / "uncommitted").write_text("no")
            tree = check.export(repo, "HEAD", ["docs/"], folder)
            self.assertEqual(len(tree), 40)
            got = sorted(str(p.relative_to(folder / "public")) for p in (folder / "public").rglob("*")
                         if p.is_file() and ".git" not in p.parts)
            self.assertEqual(got, ["README.md", "contrib/docs/kept.md"])


if __name__ == "__main__":
    unittest.main()
