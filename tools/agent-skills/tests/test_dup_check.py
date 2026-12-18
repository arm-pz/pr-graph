"""Tests for the PR graph's repo-wide duplicate-code check (tools/pr-graph/dup_check.py)."""
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pr-graph"))
import dup_check

HELPER = '''def mask_token(value):
    """Hide all but the last four characters."""
    if value is None:
        raise ValueError("nothing to mask")
    visible = value[-4:]
    hidden = "*" * (len(value) - 4)
    result = hidden + visible
    return result.strip()
'''

COPY = '''def report(token):
    # same logic, pasted instead of reused
    if token is None:
        raise ValueError("nothing to mask")
    visible = token[-4:]
    hidden = "*" * (len(token) - 4)
    result = hidden + visible
    return result.strip()
'''

RENAMED_COPY = COPY.replace("token", "value")


class CoreTest(unittest.TestCase):
    def test_new_copy_of_existing_helper_is_found(self):
        files = {"lib/helpers.py": HELPER, "app/report.py": RENAMED_COPY}
        hits = dup_check.find_duplicates(files, {"app/report.py": set(range(1, 9))}, 5)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["file"], "app/report.py")
        self.assertEqual(hits[0]["matches"][0]["file"], "lib/helpers.py")
        self.assertTrue(hits[0]["matches"][0]["existing"])

    def test_overlapping_windows_merge_into_one_block(self):
        files = {"lib/helpers.py": HELPER, "app/report.py": RENAMED_COPY}
        hit = dup_check.find_duplicates(files, {"app/report.py": set(range(1, 9))}, 3)[0]
        self.assertEqual(len(hit["matches"]), 1)
        self.assertEqual(hit["lines"][1], 8)

    def test_unchanged_duplicates_are_not_this_prs_problem(self):
        files = {"lib/helpers.py": HELPER, "app/report.py": RENAMED_COPY}
        self.assertEqual(dup_check.find_duplicates(files, {"app/other.py": {1}}, 5), [])

    def test_window_must_be_all_new_lines(self):
        files = {"lib/helpers.py": HELPER, "app/report.py": RENAMED_COPY}
        self.assertEqual(dup_check.find_duplicates(files, {"app/report.py": {4}}, 5), [])

    def test_copy_inside_the_same_pr_is_marked_as_new(self):
        files = {"a.py": HELPER, "b.py": HELPER}
        hits = dup_check.find_duplicates(files, {"a.py": set(range(1, 9)), "b.py": set(range(1, 9))}, 5)
        self.assertTrue(hits)
        self.assertFalse(hits[0]["matches"][0]["existing"])

    def test_boilerplate_lines_do_not_count(self):
        for line in ("", "   ", "}", "});", "# comment", "// comment", "import os", "from x import y", "else:"):
            self.assertIsNone(dup_check.normalize(line), line)
        self.assertEqual(dup_check.normalize("  x  =   1 + 2 "), "x = 1 + 2")

    def test_added_lines_follow_hunk_headers(self):
        diff = ("diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -3,0 +4,2 @@\n+a = 1\n+b = 2\n"
                "@@ -10 +12 @@\n-old\n+new\n--- a/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n")
        self.assertEqual(dup_check.added_lines(diff), {"x.py": {4, 5, 12}})


class GitTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.dir = holder.name
        self.git("init", "-q")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        self.write("lib/helpers.py", HELPER)
        self.write("README.md", HELPER)  # not code by default, never scanned
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD").strip()

    def git(self, *args):
        return subprocess.run(["git", "-C", self.dir, *args], check=True, capture_output=True, text=True).stdout

    def write(self, name, text):
        path = Path(self.dir, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self, files):
        for name, text in files.items():
            self.write(name, text)
        self.git("add", "-A")
        self.git("commit", "-qm", "head")
        return self.git("rev-parse", "HEAD").strip()

    def run_check(self, head, *extra):
        out = io.StringIO()
        with redirect_stdout(out):
            code = dup_check.main(["--repo-dir", self.dir, "--base", self.base, "--head", head,
                                   "--format", "json", *extra])
        return code, json.loads(out.getvalue())

    def test_pr_that_pastes_an_existing_helper_fails(self):
        code, result = self.run_check(self.commit({"app/report.py": RENAMED_COPY}))
        self.assertEqual(code, 1)
        self.assertEqual(result["duplicates"][0]["matches"][0]["file"], "lib/helpers.py")

    def test_original_code_passes(self):
        code, result = self.run_check(self.commit({"app/report.py": "def add(a, b):\n    return a + b\n"}))
        self.assertEqual((code, result["duplicates"]), (0, []))

    def test_policy_on_base_can_report_without_failing(self):
        self.write(".github/pr-graph.json", json.dumps({"duplicate_code": {"fail": False}}))
        self.git("add", "-A")
        self.git("commit", "-qm", "policy")
        self.base = self.git("rev-parse", "HEAD").strip()
        code, result = self.run_check(self.commit({"app/report.py": RENAMED_COPY}))
        self.assertEqual(code, 0)
        self.assertTrue(result["duplicates"])

    def test_policy_in_the_pr_itself_is_ignored(self):
        head = self.commit({"app/report.py": RENAMED_COPY,
                            ".github/pr-graph.json": json.dumps({"duplicate_code": {"fail": False}})})
        self.assertEqual(self.run_check(head)[0], 1)

    def test_bad_sha_is_an_error(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(dup_check.main(["--repo-dir", self.dir, "--base", "not-a-sha", "--head", "HEAD"]), 2)


if __name__ == "__main__":
    unittest.main()
