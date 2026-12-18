"""Tests for the PR graph's merge gate (tools/pr-graph/merge_gate.py).

The known-bad set is the point: every case in it must FAIL the gate, or the gate is not
trusted to merge anything. Add a case here whenever a bad PR gets past a review.
"""
import base64
import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pr-graph"))
import merge_gate

HEAD = "a" * 40
OLD = "b" * 40


def good_state():
    return {
        "repository": "demo/project",
        "number": 80,
        "base_ref": "main",
        "base_sha": OLD,
        "head_sha": HEAD,
        "draft": False,
        "mergeable": True,
        "labels": [],
        "files": ["tools/agent-skills/gen_page.py", "site/skills.json"],
        "files_listed": 2,
        "files_expected": 2,
        "statuses": {},
        "checks": [
            {"name": "check", "status": "completed", "conclusion": "success"},
            {"name": "publish", "status": "completed", "conclusion": "skipped"},
        ],
    }


def good_review():
    return {
        "repository": "demo/project", "pr": 80, "head_sha": HEAD, "base_ref": "main", "base_sha": OLD,
        "round": 1, "verdict": "pass",
        "findings": [{"id": "M1", "severity": "MEDIUM", "file": "site/skills.json",
                      "line": 3, "finding": "Blurb wording"}],
    }


def with_(base, **changes):
    out = copy.deepcopy(base)
    out.update(changes)
    return out


# name -> (state, review). Each one must fail.
KNOWN_BAD = {
    # PR #74: the reporting tool sent unmasked input to GitHub.
    "high finding (#74 unmasked input)": (good_state(), with_(good_review(), verdict="fail", findings=[
        {"id": "H1", "severity": "HIGH", "file": "tools/skill-runs/report.py", "line": 41,
         "finding": "Unmasked user input is posted to GitHub"}])),
    "fail verdict with only a medium finding": (good_state(), with_(good_review(), verdict="fail")),
    "critical finding": (good_state(), with_(good_review(), verdict="fail", findings=[
        {"id": "C1", "severity": "CRITICAL", "file": "x.py", "line": 1, "finding": "Deletes data"}])),
    "review says pass but lists a HIGH": (good_state(), with_(good_review(), findings=[
        {"id": "H2", "severity": "HIGH", "file": "x.py", "line": 1, "finding": "Race"}])),
    "stale review (head moved after review)": (good_state(), with_(good_review(), head_sha=OLD)),
    "base advanced": (with_(good_state(), base_sha="c" * 40), good_review()),
    "PR retargeted at same commit": (with_(good_state(), base_ref="release"), good_review()),
    "legacy review without base": (good_state(), {k: v for k, v in good_review().items()
                                                if k not in {"base_ref", "base_sha"}}),
    "review for a different PR": (good_state(), with_(good_review(), pr=79)),
    "malformed review (no findings key)": (good_state(), {"pr": 80, "head_sha": HEAD, "round": 1, "verdict": "pass"}),
    "short head SHA in review": (good_state(), with_(good_review(), head_sha=HEAD[:7])),
    "labelled hold (#74)": (with_(good_state(), labels=["hold"]), good_review()),
    "labelled hands-off": (with_(good_state(), labels=["hands-off"]), good_review()),
    "hold and hands-off together": (with_(good_state(), labels=["hold", "hands-off"]), good_review()),
    "mixed-case hands-off": (with_(good_state(), labels=["Hands-Off"]), good_review()),
    "labelled needs-owner (loop cap hit)": (with_(good_state(), labels=["needs-owner"]), good_review()),
    "labelled needs-redesign (finding came back after a fix)": (
        with_(good_state(), labels=["needs-redesign"]), good_review()),
    "malformed evidence (unknown kind)": (good_state(), with_(good_review(), findings=[
        {"id": "M1", "severity": "MEDIUM", "file": "a", "line": 1, "finding": "x",
         "evidence": {"kind": "vibes", "detail": "trust me"}}])),
    "malformed evidence (no detail)": (good_state(), with_(good_review(), findings=[
        {"id": "M1", "severity": "MEDIUM", "file": "a", "line": 1, "finding": "x",
         "evidence": {"kind": "test", "detail": " "}}])),
    # Evidence is reported, never a way around blocking: an opinion-only HIGH still blocks.
    "judgement-only HIGH finding": (good_state(), with_(good_review(), verdict="fail", findings=[
        {"id": "H1", "severity": "HIGH", "file": "a", "line": 1, "finding": "x",
         "evidence": {"kind": "judgement", "detail": "reads as racy"}}])),
    "changes a workflow file": (with_(good_state(), files=[".github/workflows/publish.yml"]), good_review()),
    "changes the gate itself": (with_(good_state(), files=["tools/pr-graph/merge_gate.py"]), good_review()),
    "changes CLAUDE.md rules": (with_(good_state(), files=["CLAUDE.md"]), good_review()),
    "changes an agent definition": (with_(good_state(), files=[".claude/agents/pr-fixer.md"]), good_review()),
    "file list cut off (large PR)": (with_(good_state(), files_listed=3000, files_expected=3412), good_review()),
    "file count unknown": (with_(good_state(), files_expected=None), good_review()),
    "malformed inconclusive (not a list)": (good_state(), with_(good_review(), inconclusive="I1")),
    "malformed inconclusive (entry not an object)": (good_state(), with_(good_review(), inconclusive=["I1"])),
    "merge conflict": (with_(good_state(), mergeable=False), good_review()),
    "mergeability not computed yet": (with_(good_state(), mergeable=None), good_review()),
    "pending commit status": (with_(good_state(), statuses={"build": "pending"}), good_review()),
    "failed commit status": (with_(good_state(), statuses={"build": "failure"}), good_review()),
    "errored commit status": (with_(good_state(), statuses={"build": "error"}), good_review()),
    "check failed": (with_(good_state(), checks=[
        {"name": "check", "status": "completed", "conclusion": "failure"}]), good_review()),
    "check still running": (with_(good_state(), checks=[
        {"name": "check", "status": "in_progress", "conclusion": None}]), good_review()),
    "check never ran": (with_(good_state(), checks=[
        {"name": "publish", "status": "completed", "conclusion": "skipped"}]), good_review()),
    "check skipped instead of passing": (with_(good_state(), checks=[
        {"name": "check", "status": "completed", "conclusion": "skipped"}]), good_review()),
    "another check timed out": (with_(good_state(), checks=good_state()["checks"] + [
        {"name": "lint", "status": "completed", "conclusion": "timed_out"}]), good_review()),
}


class MergeGateTest(unittest.TestCase):
    def test_other_repository_report_fails_with_identical_shas(self):
        review = with_(good_review(), repository="other/project")
        self.assertFalse(merge_gate.evaluate(good_state(), review)["pass"])

    def test_policy_uses_target_base_and_keeps_check_default(self):
        root = {"tree": [{"path": ".github", "sha": "folder"}]}
        directory = {"tree": [{"path": "pr-graph.json", "sha": "policy"}]}
        blob = {"content": base64.b64encode(b'{"required_checks":["build"]}').decode()}
        with patch.object(merge_gate, "gh", side_effect=[root, directory, blob]) as request:
            self.assertEqual(merge_gate.required_checks("example/target", OLD), ["build"])
            self.assertEqual(request.call_args_list[0].args, (f"repos/example/target/git/trees/{OLD}",))
        with patch.object(merge_gate, "gh", return_value={"tree": []}):
            self.assertEqual(merge_gate.required_checks("example/target", OLD), ["check"])

    def test_policy_without_required_checks_keeps_the_default(self):
        root = {"tree": [{"path": ".github", "sha": "folder"}]}
        directory = {"tree": [{"path": "pr-graph.json", "sha": "policy"}]}
        blob = {"content": base64.b64encode(b'{"record_authors":["graph-app[bot]"]}').decode()}
        with patch.object(merge_gate, "gh", side_effect=[root, directory, blob]):
            self.assertEqual(merge_gate.required_checks("example/target", OLD), ["check"])
        bad = {"content": base64.b64encode(b'{"required_checks":[]}').decode()}
        with patch.object(merge_gate, "gh", side_effect=[root, directory, bad]):
            with self.assertRaises(merge_gate.GateError):
                merge_gate.required_checks("example/target", OLD)

    def test_blocking_findings_are_grouped_by_evidence(self):
        review = with_(good_review(), verdict="fail", findings=[
            {"id": "H1", "severity": "HIGH", "file": "a", "line": 1, "finding": "x",
             "evidence": {"kind": "test", "detail": "test_mask fails"}},
            {"id": "H2", "severity": "HIGH", "file": "a", "line": 2, "finding": "y",
             "evidence": {"kind": "judgement", "detail": "naming hides intent"}},
            {"id": "C1", "severity": "CRITICAL", "file": "a", "line": 3, "finding": "z"},
            {"id": "M1", "severity": "MEDIUM", "file": "a", "line": 4, "finding": "w",
             "evidence": {"kind": "rule", "detail": "ruff E501"}}])
        verdict = merge_gate.evaluate(good_state(), review)
        self.assertFalse(verdict["pass"])
        self.assertEqual(verdict["blocking_evidence"], {"test": ["H1"], "judgement": ["H2"], "unstated": ["C1"]})
        self.assertEqual(merge_gate.evaluate(good_state(), good_review())["blocking_evidence"], {})

    def test_project_specific_checks(self):
        state = with_(good_state(), checks=[{"name": "build", "status": "completed", "conclusion": "success"}],
                      statuses={"lint": "success"})
        self.assertTrue(merge_gate.evaluate(state, good_review(), ["build", "lint"])["pass"])
        self.assertFalse(merge_gate.evaluate(state, good_review(), ["build", "test"])["pass"])

    def test_passing_review_cannot_override_the_pre_pass(self):
        # Issue #3: a secret found by the pre-pass blocks even when the model review passes,
        # and a pre-pass that is missing or still running is never treated as clean.
        required = ["check", "pre-pass"]
        ok = {"name": "pre-pass", "status": "completed", "conclusion": "success"}
        base = good_state()["checks"]
        self.assertTrue(merge_gate.evaluate(with_(good_state(), checks=base + [ok]), good_review(), required)["pass"])
        for pre_pass in ({"name": "pre-pass", "status": "completed", "conclusion": "failure"},
                         {"name": "pre-pass", "status": "in_progress", "conclusion": None},
                         None):
            state = with_(good_state(), checks=base + ([pre_pass] if pre_pass else []))
            verdict = merge_gate.evaluate(state, good_review(), required)
            self.assertFalse(verdict["pass"], pre_pass)

    def test_distribution_adapter_changes_need_a_human(self):
        repo = "arm-pz/pr-graph"
        state = with_(good_state(), repository=repo, files=["adapters/codex"])
        self.assertFalse(merge_gate.evaluate(state, with_(good_review(), repository=repo))["pass"])

    def test_clean_pr_passes(self):
        verdict = merge_gate.evaluate(good_state(), good_review())
        self.assertTrue(verdict["pass"], verdict["reasons"])

    def test_fetch_uses_latest_status_per_context(self):
        pr = {"state": "open", "head": {"sha": HEAD}, "base": {"sha": OLD, "ref": "main"}}
        statuses = [{"context": "Build", "state": "success"},
                    {"context": "lint", "state": "pending"},
                    {"context": "build", "state": "failure"}]
        with (
            patch.object(merge_gate, "gh", return_value=pr),
            patch.object(merge_gate, "paged", side_effect=[[], [], statuses]) as paged,
        ):
            state = merge_gate.fetch_state(80, "demo/project")
        paged.assert_called_with(f"repos/demo/project/commits/{HEAD}/statuses")
        self.assertEqual(state["statuses"], {"build": "success", "lint": "pending"})
        self.assertTrue(merge_gate.evaluate(with_(good_state(), statuses={"build": "success"}),
                                            good_review())["pass"])

    def test_medium_and_low_findings_do_not_block(self):
        review = with_(good_review(), findings=[
            {"id": "M1", "severity": "MEDIUM", "file": "a", "line": 1, "finding": "x"},
            {"id": "L1", "severity": "LOW", "file": "a", "line": None, "finding": "y"}])
        self.assertTrue(merge_gate.evaluate(good_state(), review)["pass"])

    def test_every_known_bad_case_fails(self):
        for name, (state, review) in KNOWN_BAD.items():
            with self.subTest(name):
                verdict = merge_gate.evaluate(state, review)
                self.assertFalse(verdict["pass"], f"gate let through: {name}")
                self.assertTrue(verdict["reasons"])

    def test_known_bad_set_is_large_enough_to_trust(self):
        self.assertGreaterEqual(len(KNOWN_BAD), 10)

    def test_inconclusive_findings_do_not_block_but_are_reported(self):
        review = with_(good_review(), inconclusive=[
            {"id": "I1", "file": "tools/skill-runs/report.py", "line": 12,
             "finding": "May leak a token", "reason": "needs a live GitHub token", "would_be": "HIGH"}])
        verdict = merge_gate.evaluate(good_state(), review)
        self.assertTrue(verdict["pass"], verdict["reasons"])
        self.assertEqual(verdict["inconclusive"], ["I1"])

    def test_draft_passes_but_is_flagged_for_ready(self):
        verdict = merge_gate.evaluate(with_(good_state(), draft=True), good_review())
        self.assertTrue(verdict["pass"])
        self.assertTrue(verdict["draft"])

    def test_reasons_name_every_problem(self):
        state = with_(good_state(), labels=["hold"], mergeable=False)
        review = with_(good_review(), head_sha=OLD)
        reasons = " | ".join(merge_gate.evaluate(state, review)["reasons"])
        for word in ("stale review", "merge conflict", "hold"):
            self.assertIn(word, reasons)

    def test_renamed_protected_file_is_protected(self):
        self.assertTrue(merge_gate.is_protected(".github/workflows/health.yml"))
        self.assertFalse(merge_gate.is_protected("github/notes.md"))


if __name__ == "__main__":
    unittest.main()
