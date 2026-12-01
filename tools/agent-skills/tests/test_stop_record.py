"""Tests for the PR graph's stop record (tools/pr-graph/stop_record.py)."""
import base64
import json
import io
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from contextlib import redirect_stdout
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pr-graph"))
import stop_record

REPO = "demo/project"
HEAD1, HEAD2, HEAD3 = "1" * 40, "2" * 40, "3" * 40
BASE = "b" * 40
NOW = datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc)


def finding(id_, text, *, file="app.py", severity="HIGH", prior=None, key=None, kind="judgement"):
    f = {"id": id_, "severity": severity, "file": file, "line": 3, "finding": text,
         "evidence": {"kind": kind, "detail": "why the reviewer thinks so"}}
    if prior:
        f["prior_id"] = prior
    if key:
        f["key"] = key
    return f


def review(rnd, head, findings):
    return {"repository": REPO, "pr": 7, "head_sha": head, "base_ref": "main", "base_sha": BASE,
            "round": rnd, "verdict": "fail" if any(f["severity"] in ("HIGH", "CRITICAL") for f in findings) else "pass",
            "findings": findings}


def fix(rnd, results):
    return {"repository": REPO, "pr": 7, "review_head_sha": HEAD1, "new_head_sha": HEAD2, "round": rnd,
            "results": [{"id": i, "status": s, "note": f"{s} note", "commit": "abc1234",
                         "approach": f"tried {i} in round {rnd}"} for i, s in results]}


def comment(entry, login="arm-pz", created="2026-12-01T03:00:00Z", id_=1):
    return {"id": id_, "created_at": created, "user": {"login": login}, "body": stop_record.render_comment(entry)}


class ReturnedFindingsTest(unittest.TestCase):
    def test_finding_back_in_round_two_after_fix_is_returned(self):
        r1 = review(1, HEAD1, [finding("H1", "Token is logged")])
        r2 = review(2, HEAD2, [finding("H1", "Token is still logged", prior="H1")])
        found = stop_record.returned_findings(r2, r1, fix(1, [("H1", "fixed")]))
        self.assertEqual([f["id"] for f in found], ["H1"])

    def test_new_finding_in_round_two_is_not_returned(self):
        r1 = review(1, HEAD1, [finding("H1", "Token is logged")])
        r2 = review(2, HEAD2, [finding("H1", "Race in cache", file="cache.py")])
        self.assertEqual(stop_record.returned_findings(r2, r1, fix(1, [("H1", "fixed")])), [])

    def test_wont_fix_coming_back_is_a_disagreement_not_a_return(self):
        r1 = review(1, HEAD1, [finding("H1", "Token is logged")])
        r2 = review(2, HEAD2, [finding("H1", "Token is logged", prior="H1")])
        self.assertEqual(stop_record.returned_findings(r2, r1, fix(1, [("H1", "wont_fix")])), [])

    def test_medium_findings_never_count(self):
        r1 = review(1, HEAD1, [finding("M1", "Naming", severity="MEDIUM")])
        r2 = review(2, HEAD2, [finding("M1", "Naming", severity="MEDIUM", prior="M1")])
        self.assertEqual(stop_record.returned_findings(r2, r1, fix(1, [("M1", "fixed")])), [])

    def test_match_by_key_when_prior_id_is_missing(self):
        r1 = review(1, HEAD1, [finding("H1", "Token is logged", key="token-logged")])
        r2 = review(2, HEAD2, [finding("H3", "Different words", key="token-logged")])
        self.assertEqual(len(stop_record.returned_findings(r2, r1, fix(1, [("H1", "fixed")]))), 1)

    def test_fix_that_failed_in_an_earlier_run_counts_in_round_one(self):
        known = [{"key": "token-logged", "attempts": [{"round": 1, "status": "fixed"}], "returned": True}]
        r1 = review(1, HEAD3, [finding("H1", "Token logged", key="token-logged")])
        found = stop_record.returned_findings(r1, known=known)
        self.assertEqual(found[0]["why"], "a fix in an earlier run did not hold")

    def test_unverified_fix_from_an_earlier_run_does_not_count(self):
        # An escalation stopped that run before anyone re-reviewed the fix, so it never failed.
        known = [{"key": "token-logged", "attempts": [{"round": 1, "status": "fixed"}], "returned": False}]
        r1 = review(1, HEAD3, [finding("H1", "Token logged", key="token-logged")])
        self.assertEqual(stop_record.returned_findings(r1, known=known), [])


class EntryTest(unittest.TestCase):
    def run_that_returned(self):
        r1 = review(1, HEAD1, [finding("H1", "Token is logged"), finding("H2", "No timeout", file="net.py")])
        r2 = review(2, HEAD2, [finding("H1", "Token is still logged", prior="H1")])
        return [r1, r2], [fix(1, [("H1", "fixed"), ("H2", "fixed")])]

    def test_record_keeps_attempts_and_calls_it_design(self):
        reviews, fixes = self.run_that_returned()
        entry = stop_record.build_entry(repository=REPO, pr=7, run_id="20261201-0300", reason="recurring_finding",
                                        reviews=reviews, fixes=fixes, now=NOW)
        self.assertEqual(stop_record.check_entry(entry), [])
        self.assertEqual(entry["diagnosis"], "design")
        self.assertEqual(entry["head_sha"], HEAD2)
        token = next(f for f in entry["findings"] if f["file"] == "app.py")
        self.assertTrue(token["returned"])
        self.assertTrue(token["open"])
        self.assertEqual(token["attempts"][0]["approach"], "tried H1 in round 1")
        self.assertEqual(token["ids"], ["H1@1", "H1@2"])
        timeout = next(f for f in entry["findings"] if f["file"] == "net.py")
        self.assertFalse(timeout["open"])
        self.assertFalse(timeout["returned"])

    def test_new_findings_each_round_is_a_fix_problem(self):
        r1 = review(1, HEAD1, [finding("H1", "Token is logged")])
        r2 = review(2, HEAD2, [finding("H1", "Null deref in new branch", file="other.py")])
        r3 = review(3, HEAD3, [finding("H1", "Off by one", file="third.py")])
        entry = stop_record.build_entry(repository=REPO, pr=7, run_id="r", reason="round_limit",
                                        reviews=[r1, r2, r3],
                                        fixes=[fix(1, [("H1", "fixed")]), fix(2, [("H1", "fixed")])], now=NOW)
        self.assertEqual(entry["diagnosis"], "fix")

    def test_gate_hold_keeps_a_passing_review_and_the_reasons(self):
        r1 = review(1, HEAD1, [finding("M1", "Naming", severity="MEDIUM")])
        entry = stop_record.build_entry(repository=REPO, pr=7, run_id="r", reason="gate_held", reviews=[r1],
                                        gate={"pass": False, "reasons": ["labelled `hold`"]}, now=NOW)
        self.assertEqual(entry["diagnosis"], "external")
        self.assertEqual(entry["review"], r1)
        self.assertEqual(entry["gate_reasons"], ["labelled `hold`"])

    def test_bad_reason_and_diagnosis_are_refused(self):
        r1 = review(1, HEAD1, [])
        with self.assertRaises(ValueError):
            stop_record.build_entry(repository=REPO, pr=7, run_id="r", reason="tired", reviews=[r1])
        with self.assertRaises(ValueError):
            stop_record.build_entry(repository=REPO, pr=7, run_id="r", reason="round_limit", reviews=[r1],
                                    diagnosis="vibes")


class CommentRoundTripTest(unittest.TestCase):
    def entry(self, head=HEAD2, reason="recurring_finding"):
        r1 = review(1, HEAD1, [finding("H1", "Token logged")])
        r2 = review(2, head, [finding("H1", "Token | still logged --> <b>x</b>", prior="H1")])
        return stop_record.build_entry(repository=REPO, pr=7, run_id="20261201-0300", reason=reason,
                                       reviews=[r1, r2], fixes=[fix(1, [("H1", "fixed")])], now=NOW)

    def test_round_trip_survives_markdown_and_comment_breakers(self):
        entry = self.entry()
        body = stop_record.render_comment(entry)
        self.assertIn("design problem", body)
        self.assertIn("\\|", body)
        self.assertNotIn("<b>", body.split("<!--")[0])
        records = stop_record.parse_comments([comment(entry)], REPO, 7, {"arm-pz"})
        self.assertEqual(records, [entry])

    def test_huge_record_still_fits_in_one_comment(self):
        many = [finding(f"H{i}", "x" * 2000, file=f"f{i}.py") for i in range(1, 60)]
        r1 = review(1, HEAD1, many)
        entry = stop_record.build_entry(repository=REPO, pr=7, run_id="r", reason="round_limit",
                                        reviews=[r1], fixes=[fix(1, [(f"H{i}", "fixed") for i in range(1, 60)])])
        small = stop_record.fit_for_comment(entry)
        self.assertLessEqual(len(stop_record.render_comment(small)), stop_record.COMMENT_LIMIT)
        self.assertEqual([f["key"] for f in small["findings"]], [f["key"] for f in entry["findings"]])
        parsed = stop_record.parse_comments([comment(small)], REPO, 7, {"arm-pz"})
        self.assertEqual(len(parsed), 1)

    def test_untrusted_author_is_ignored(self):
        records = stop_record.parse_comments([comment(self.entry(), login="drive-by")], REPO, 7, {"arm-pz"})
        self.assertEqual(records, [])

    def test_record_for_another_pr_or_repo_is_ignored(self):
        entry = self.entry()
        self.assertEqual(stop_record.parse_comments([comment(entry)], REPO, 8, {"arm-pz"}), [])
        self.assertEqual(stop_record.parse_comments([comment(entry)], "other/repo", 7, {"arm-pz"}), [])

    def test_garbage_marker_is_ignored(self):
        bad = {"id": 1, "created_at": "x", "user": {"login": "arm-pz"},
               "body": "<!-- pr-graph:stop-record@1 " + base64.b64encode(b'{"schema":"nope"}').decode() + " -->"}
        self.assertEqual(stop_record.parse_comments([bad], REPO, 7, {"arm-pz"}), [])

    def test_records_come_back_oldest_first(self):
        first, second = self.entry(head=HEAD2), self.entry(head=HEAD3)
        comments = [comment(second, created="2026-12-02T03:00:00Z", id_=2), comment(first, id_=1)]
        records = stop_record.parse_comments(comments, REPO, 7, {"ARM-PZ"})
        self.assertEqual([r["head_sha"] for r in records], [HEAD2, HEAD3])


class PlanTest(unittest.TestCase):
    def stopped(self, reason="recurring_finding", head=HEAD2):
        r1 = review(1, HEAD1, [finding("H1", "Token logged", key="token-logged")])
        r2 = review(2, head, [finding("H1", "Token logged", key="token-logged", prior="H1")])
        return stop_record.build_entry(repository=REPO, pr=7, run_id="night-1", reason=reason,
                                       reviews=[r1, r2], fixes=[fix(1, [("H1", "fixed")])], now=NOW)

    def test_no_records_reviews_from_round_one(self):
        self.assertEqual(stop_record.plan([], HEAD1, "main", BASE)["action"], "review")

    def test_unchanged_head_after_a_human_stop_is_skipped(self):
        result = stop_record.plan([self.stopped()], HEAD2, "main", BASE)
        self.assertEqual(result["action"], "skip")
        self.assertIn("push a change", result["why"])

    def test_new_push_reviews_again_with_known_attempts(self):
        result = stop_record.plan([self.stopped()], HEAD3, "main", BASE)
        self.assertEqual(result["action"], "review")
        self.assertEqual(result["known"][0]["key"], "token-logged")
        self.assertEqual(result["known"][0]["attempts"][0]["run_id"], "night-1")
        r1 = review(1, HEAD3, [finding("H1", "Token logged", key="token-logged")])
        self.assertTrue(stop_record.returned_findings(r1, known=result["known"]))

    def test_moved_base_is_not_unchanged(self):
        self.assertEqual(stop_record.plan([self.stopped()], HEAD2, "main", "c" * 40)["action"], "review")

    def test_unchanged_gate_hold_goes_straight_to_the_gate(self):
        r1 = review(1, HEAD1, [])
        entry = stop_record.build_entry(repository=REPO, pr=7, run_id="n", reason="gate_held", reviews=[r1],
                                        gate={"reasons": ["labelled `hold`"]}, now=NOW)
        result = stop_record.plan([entry], HEAD1, "main", BASE)
        self.assertEqual(result["action"], "gate")
        self.assertEqual(result["review"], r1)
        same = stop_record.build_entry(repository=REPO, pr=7, run_id="n2", reason="gate_held", reviews=[r1],
                                       gate={"reasons": ["labelled `hold`"]}, now=NOW)
        self.assertTrue(stop_record.repeats_last_hold(same, result))
        changed = dict(same, gate_reasons=["check `check` failure"])
        self.assertFalse(stop_record.repeats_last_hold(changed, result))

    def test_gate_hold_with_blocking_review_is_never_reused(self):
        r1 = review(1, HEAD1, [finding("H1", "x")])
        entry = stop_record.build_entry(repository=REPO, pr=7, run_id="n", reason="gate_held", reviews=[r1],
                                        gate={"reasons": ["blocking findings: H1"]}, now=NOW)
        self.assertNotIn("review", entry)
        self.assertEqual(stop_record.plan([entry], HEAD1, "main", BASE)["action"], "review")


class CommandTest(unittest.TestCase):
    def tmpdir(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        return Path(holder.name)

    def test_write_posts_a_new_comment_and_never_edits(self):
        tmp = self.tmpdir()
        r1 = tmp / "r1.json"
        r1.write_text(json.dumps(review(1, HEAD1, [finding("H1", "x")])))
        calls = []

        def fake_gh(path, method="GET", fields=None):
            calls.append((path, method))
            return {"html_url": "https://github.com/demo/project/pull/7#issuecomment-1"}

        with patch.object(stop_record, "gh", side_effect=fake_gh), redirect_stdout(io.StringIO()):
            code = stop_record.main(["write", "--pr", "7", "--repo", REPO, "--run-id", "r",
                                     "--reason", "round_limit", "--reviews", str(r1),
                                     "--out", str(tmp / "entry.json"), "--post"])
        self.assertEqual(code, 0)
        self.assertEqual(calls, [("repos/demo/project/issues/7/comments", "POST")])
        self.assertEqual(json.loads((tmp / "entry.json").read_text())["reason"], "round_limit")

    def test_returned_exit_code(self):
        tmp = self.tmpdir()
        files = {"r1": review(1, HEAD1, [finding("H1", "x")]),
                 "r2": review(2, HEAD2, [finding("H1", "x", prior="H1")]),
                 "f1": fix(1, [("H1", "fixed")])}
        for name, data in files.items():
            (tmp / f"{name}.json").write_text(json.dumps(data))
        args = ["returned", "--review", str(tmp / "r2.json"), "--previous", str(tmp / "r1.json"),
                "--fix", str(tmp / "f1.json")]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(stop_record.main(args), 1)
            self.assertEqual(stop_record.main(["returned", "--review", str(tmp / "r1.json")]), 0)


if __name__ == "__main__":
    unittest.main()
