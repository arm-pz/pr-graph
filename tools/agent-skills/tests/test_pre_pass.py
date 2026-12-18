"""Tests for the PR graph's no-token pre-pass (tools/pr-graph/pre_pass.py).

gitleaks is replaced by a small fake on PATH that reports any line containing FAKE_SECRET_ in the
commits it is asked to scan, so these tests run without gitleaks installed. The lint tests use the
real ruff and are skipped when it is not installed.
"""
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pr-graph"))
import pre_pass

FAKE_GITLEAKS = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, subprocess, sys
    args = sys.argv[1:]
    with open(os.environ["FAKE_GITLEAKS_ARGS"], "w") as fh:
        json.dump(args, fh)
    if os.environ.get("FAKE_GITLEAKS_FAIL"):
        print("boom FAKE_SECRET_should_not_leak", file=sys.stderr)
        sys.exit(3)
    value = lambda flag: args[args.index(flag) + 1]
    repo, report = args[-1], value("--report-path")
    log = subprocess.run(["git", "-C", repo, "log", "-p", "--format=commit %H", value("--log-opts")],
                         capture_output=True, text=True, check=True).stdout
    found, commit, path, line = [], "", "", 0
    for raw in log.splitlines():
        if raw.startswith("commit "):
            commit = raw.split()[1]
        elif raw.startswith("+++ b/"):
            path = raw[6:]
        elif raw.startswith("@@"):
            line = int(raw.split("+")[1].split(",")[0].split(" ")[0])
        elif raw.startswith("+") and not raw.startswith("+++"):
            if "FAKE_SECRET_" in raw:
                found.append({"RuleID": "generic-api-key", "File": path, "StartLine": line,
                              "Commit": commit, "Secret": "FAKE_SECRET_aaaa", "Match": raw[1:]})
            line += 1
        elif raw.startswith(" "):
            line += 1
    with open(report, "w") as fh:
        json.dump(found, fh)
''')


class CoreTest(unittest.TestCase):
    def test_gitleaks_report_is_redacted(self):
        report = [{"RuleID": "aws-access-token", "File": "app/x.py", "StartLine": 3, "Commit": "c" * 40,
                   "Secret": "AKIAEXAMPLE", "Match": "key = 'AKIAEXAMPLE'"}]
        parsed = pre_pass.parse_gitleaks(report)
        self.assertEqual(parsed, [{"rule": "aws-access-token", "file": "app/x.py", "line": 3, "commit": "c" * 12}])
        self.assertNotIn("AKIA", json.dumps(parsed))

    def test_ruff_findings_only_on_added_lines(self):
        root = "/tmp/scan"
        report = [
            {"code": "E722", "filename": "/tmp/scan/app/x.py", "location": {"row": 4}, "message": "bare except"},
            {"code": "B006", "filename": "/tmp/scan/app/x.py", "location": {"row": 9}, "message": "mutable default"},
        ]
        found = pre_pass.parse_ruff(report, root, {"app/x.py": {4}}, {"E722"})
        self.assertEqual(found, [{"rule": "E722", "file": "app/x.py", "line": 4, "message": "bare except",
                                  "blocking": True}])

    def test_outcome(self):
        clean = {"secrets": [], "lint": {"checked": True, "findings": []}, "blocking_rules": []}
        self.assertEqual(pre_pass.outcome(clean), 0)
        advisory = dict(clean, lint={"checked": True, "findings": [{"blocking": False}]})
        self.assertEqual(pre_pass.outcome(advisory), 0)
        self.assertEqual(pre_pass.outcome(dict(clean, secrets=[{"rule": "x"}])), 1)
        self.assertEqual(pre_pass.outcome(dict(clean, lint={"checked": True, "findings": [{"blocking": True}]})), 1)
        unchecked = dict(clean, blocking_rules=["E722"], lint={"checked": False, "findings": []})
        self.assertEqual(pre_pass.outcome(unchecked), 2)


class GitTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.dir = os.path.join(holder.name, "repo")
        self.bin = os.path.join(holder.name, "bin")
        os.makedirs(self.dir)
        os.makedirs(self.bin)
        fake = os.path.join(self.bin, "gitleaks")
        Path(fake).write_text(FAKE_GITLEAKS)
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)
        self.args_file = os.path.join(holder.name, "gitleaks-args.json")
        path = self.bin + os.pathsep + os.environ.get("PATH", "")
        env = patch.dict(os.environ, {"PATH": path, "FAKE_GITLEAKS_ARGS": self.args_file})
        env.start()
        self.addCleanup(env.stop)
        self.git("init", "-q")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        self.write("app/__init__.py", "")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD").strip()

    def git(self, *args):
        return subprocess.run(["git", "-C", self.dir, *args], check=True, capture_output=True, text=True).stdout

    def write(self, name, text):
        path = Path(self.dir, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self, files, remove=()):
        for name, text in files.items():
            self.write(name, text)
        for name in remove:
            Path(self.dir, name).unlink()
        self.git("add", "-A")
        self.git("commit", "-qm", "change")
        return self.git("rev-parse", "HEAD").strip()

    def set_policy(self, policy):
        self.write(".github/pr-graph.json", json.dumps(policy))
        self.git("add", "-A")
        self.git("commit", "-qm", "policy")
        self.base = self.git("rev-parse", "HEAD").strip()

    def run_check(self, head):
        out = io.StringIO()
        with redirect_stdout(out):
            code = pre_pass.main(["--repo-dir", self.dir, "--base", self.base, "--head", head, "--format", "json"])
        return code, json.loads(out.getvalue())

    def test_secret_fails_the_check_without_leaking_it(self):
        code, result = self.run_check(self.commit({"app/conf.py": "VALUE = 'FAKE_SECRET_aaaa'\n"}))
        self.assertEqual(code, 1)
        self.assertEqual([(s["file"], s["line"]) for s in result["secrets"]], [("app/conf.py", 1)])
        self.assertNotIn("FAKE_SECRET_", json.dumps(result))

    def test_secret_removed_in_a_later_commit_still_fails(self):
        self.commit({"app/conf.py": "VALUE = 'FAKE_SECRET_aaaa'\n"})
        head = self.commit({}, remove=["app/conf.py"])
        code, result = self.run_check(head)
        self.assertEqual(code, 1)
        self.assertEqual(result["secrets"][0]["file"], "app/conf.py")

    def test_gitleaks_runs_with_trusted_settings(self):
        self.run_check(self.commit({"app/ok.py": "X = 1\n"}))
        args = json.loads(Path(self.args_file).read_text())
        self.assertEqual(args[0], "git")
        for flag in ("--redact", "--ignore-gitleaks-allow", "--config", "--gitleaks-ignore-path"):
            self.assertIn(flag, args)
        self.assertNotEqual(args[args.index("--config") + 1], os.path.join(self.dir, ".gitleaks.toml"))

    def test_missing_gitleaks_is_not_checked_never_clean(self):
        head = self.commit({"app/ok.py": "X = 1\n"})
        with patch.object(pre_pass.shutil, "which", lambda name: None):
            code, result = self.run_check(head)
        self.assertEqual(code, 2)
        self.assertIn("not checked", result["error"])

    def test_gitleaks_error_is_not_checked_and_hides_its_log(self):
        head = self.commit({"app/ok.py": "X = 1\n"})
        with patch.dict(os.environ, {"FAKE_GITLEAKS_FAIL": "1"}):
            code, result = self.run_check(head)
        self.assertEqual(code, 2)
        self.assertNotIn("FAKE_SECRET_", json.dumps(result))

    def test_policy_in_the_pr_itself_is_ignored(self):
        head = self.commit({".github/pr-graph.json": json.dumps({"pre_pass": {"lint": False}}),
                            "app/conf.py": "VALUE = 'FAKE_SECRET_aaaa'\n"})
        self.assertEqual(self.run_check(head)[0], 1)

    def test_policy_cannot_turn_secrets_off(self):
        self.set_policy({"pre_pass": {"secrets": False}})
        code, result = self.run_check(self.commit({"app/ok.py": "X = 1\n"}))
        self.assertEqual(code, 2)
        self.assertIn("unknown pre_pass setting", result["error"])

    def test_blocking_rule_must_be_linted(self):
        self.set_policy({"pre_pass": {"blocking_rules": ["E999"]}})
        code, result = self.run_check(self.commit({"app/ok.py": "X = 1\n"}))
        self.assertEqual(code, 2)
        self.assertIn("must also be in lint_rules", result["error"])

    @unittest.skipUnless(shutil.which("ruff"), "ruff not installed")
    def test_lint_is_advisory_and_limited_to_new_lines(self):
        self.write("app/old.py", "def legacy(x=[]):\n    return x\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "old code")
        self.base = self.git("rev-parse", "HEAD").strip()
        new = "def f(x=[]):\n    try:\n        return x\n    except:  # noqa: E722\n        return None\n"
        code, result = self.run_check(self.commit({"app/new.py": new}))
        self.assertEqual(code, 0)
        rules = {(f["file"], f["rule"]) for f in result["lint"]["findings"]}
        self.assertEqual(rules, {("app/new.py", "B006"), ("app/new.py", "E722")})

    @unittest.skipUnless(shutil.which("ruff"), "ruff not installed")
    def test_blocking_rule_fails_and_pr_ruff_config_is_ignored(self):
        self.set_policy({"pre_pass": {"blocking_rules": ["E722"]}})
        head = self.commit({"pyproject.toml": "[tool.ruff.lint]\nignore = ['E722']\n",
                            "app/new.py": "try:\n    pass\nexcept:\n    pass\n"})
        code, result = self.run_check(head)
        self.assertEqual(code, 1)
        self.assertTrue(result["lint"]["findings"][0]["blocking"])

    def test_missing_ruff_with_blocking_rules_is_not_checked(self):
        self.set_policy({"pre_pass": {"blocking_rules": ["E722"]}})
        head = self.commit({"app/new.py": "X = 1\n"})
        real = shutil.which
        with patch.object(pre_pass.shutil, "which", lambda name: None if name == "ruff" else real(name)):
            code, result = self.run_check(head)
        self.assertEqual(code, 2)
        self.assertFalse(result["lint"]["checked"])


if __name__ == "__main__":
    unittest.main()
