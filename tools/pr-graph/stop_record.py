#!/usr/bin/env python3
"""The PR graph's stop record: an append-only memory of why a PR stopped, kept on the PR itself.

    python tools/pr-graph/stop_record.py plan     --pr N [--repo R] --out plan.json
    python tools/pr-graph/stop_record.py returned --review cur.json [--previous prev.json --fix fix.json] [--plan plan.json]
    python tools/pr-graph/stop_record.py write    --pr N [--repo R] --run-id ID --reason REASON \\
        --reviews r1.json [r2.json ...] [--fixes f1.json ...] [--gate verdict.json] [--plan plan.json] \\
        --out entry.json [--post]

When the graph stops a PR (round limit, a finding that came back after a fix, an escalation, or a
gate hold), `write` builds one record of the blocking findings, what each fix attempt tried, and
whether it looks like a fix problem or a design problem. With --post it adds that record to the PR
as a new comment. It never edits or deletes an earlier comment, so the history stays whole.

The next run calls `plan` before reviewing. It reads every record on the PR that a trusted author
wrote and says what to do:
  skip    the head and base haven't changed since a stop that needs a human. Don't spend rounds.
  gate    the head and base haven't changed since a gate hold with a passing review. Re-run only
          the gate, with that review.
  review  review from round 1, passing the known findings and their earlier attempts to the
          reviewer and fixer, so neither repeats a fix that already failed.

`returned` lists blocking findings that came back after the fixer reported them fixed, in this run
or (with --plan) in an earlier one. Any result means another patch is not the sensible next step:
the conductor labels the PR `needs-redesign` and stops instead of spending another round.

Trust: only comments whose GitHub author is the authenticated `gh` user, a login in the base
branch's `.github/pr-graph.json` `record_authors`, or a --trusted-author are read. A record can
only make the graph do less (skip, stop early) or re-gate an unchanged head; merge_gate.py still
checks every condition itself.

Exit codes: 0 ok (for `returned`: nothing came back), 1 `returned` found findings, 2 error.
"""
import argparse
import base64
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import merge_gate  # noqa: E402  (shares the gate's GitHub helpers and policy reader)
from merge_gate import BLOCKING_SEVERITIES, REPOSITORY, SHA, GateError, cli, evidence_kind, gh, paged  # noqa: E402

SCHEMA = "pr-graph/stop-record@1"
MARKER = re.compile(r"<!-- pr-graph:stop-record@1 ([A-Za-z0-9+/=]+) -->")
REASONS = ("recurring_finding", "round_limit", "escalated", "gate_held")
DIAGNOSES = ("design", "fix", "external")
# Stops that need a human before another round could help.
NEEDS_HUMAN = {"recurring_finding", "round_limit", "escalated"}
REASON_TEXT = {
    "recurring_finding": "a finding came back after it was reported fixed",
    "round_limit": "blocking findings were still open after the last round",
    "escalated": "the fixer escalated a finding to a human",
    "gate_held": "the merge gate held it",
}
DIAGNOSIS_TEXT = {
    "design": "looks like a design problem: another patch is unlikely to help",
    "fix": "looks like a fix problem: the approach may hold with a better patch",
    "external": "outside the code: labels, CI, conflicts or protected paths",
}


# ---- pure logic (tested without GitHub) ------------------------------------------------------

def finding_key(finding):
    """A finding's identity across rounds and runs. Reviewer IDs (H1) restart every round, so use
    the reviewer's stable `key` when it gave one, else the file and the finding text."""
    key = finding.get("key")
    if isinstance(key, str) and key.strip():
        return key.strip().casefold()
    text = re.sub(r"\s+", " ", str(finding.get("finding", ""))).strip().casefold()
    return f"{finding.get('file', '')}::{text[:120]}"


def blocking(review):
    return [f for f in (review or {}).get("findings", [])
            if isinstance(f, dict) and f.get("severity") in BLOCKING_SEVERITIES]


def build_threads(reviews, fixes):
    """Follow each blocking finding through the rounds of one run.

    reviews: review reports in round order. fixes: fix reports in round order (fix N answers
    review N). A finding continues an earlier one through its `prior_id`, or failing that its key.
    Returns threads in first-seen order with the attempts made on each.
    """
    fixes_by_round = {f.get("round"): f for f in fixes if isinstance(f, dict)}
    threads, by_key = [], {}
    previous = {}  # id in the previous round -> thread
    for review in reviews:
        rnd = review.get("round")
        current = {}
        for f in blocking(review):
            thread = previous.get(f.get("prior_id")) if f.get("prior_id") else None
            if thread is None:
                thread = by_key.get(finding_key(f))
            if thread is None:
                thread = {"key": finding_key(f), "attempts": [], "rounds": [], "ids": []}
                threads.append(thread)
            if thread["rounds"] and thread["attempts"] and thread["attempts"][-1]["status"] == "fixed":
                thread["returned"] = True
            thread.update(severity=f["severity"], file=f.get("file", ""), finding=f.get("finding", ""),
                          evidence=evidence_kind(f))
            if isinstance(f.get("evidence"), dict):
                thread["evidence_detail"] = str(f["evidence"].get("detail", ""))[:300]
            thread["rounds"].append(rnd)
            thread["ids"].append(f"{f.get('id', '?')}@{rnd}")
            by_key[thread["key"]] = thread
            current[f.get("id")] = thread
        fix = fixes_by_round.get(rnd)
        for result in (fix or {}).get("results", []):
            thread = current.get(result.get("id"))
            if thread is not None:
                attempt = {"round": rnd, "status": result.get("status"), "note": result.get("note", "")}
                for extra in ("commit", "approach"):
                    if result.get(extra):
                        attempt[extra] = result[extra]
                thread["attempts"].append(attempt)
        previous = current
    last_round = reviews[-1].get("round") if reviews else None
    for thread in threads:
        thread["open"] = bool(thread["rounds"]) and thread["rounds"][-1] == last_round
        thread.setdefault("returned", False)
    return threads


def returned_findings(review, previous=None, fix=None, known=()):
    """Blocking findings in `review` that came back after the fixer reported them fixed.

    In this run: a finding whose prior_id (or key) points at a previous-round finding the fix
    report marks `fixed`. From earlier runs: a finding whose key is in `known` (a plan's list) and
    came back after a fix there, since patching it has already failed once. A fix an earlier run
    never got to re-review doesn't count.
    """
    fixed_ids = {r.get("id") for r in (fix or {}).get("results", []) if r.get("status") == "fixed"}
    fixed_keys = {finding_key(f) for f in blocking(previous) if f.get("id") in fixed_ids}
    failed_before = {k["key"] for k in known if k.get("returned")}
    out = []
    for f in blocking(review):
        key = finding_key(f)
        if f.get("prior_id") in fixed_ids or key in fixed_keys:
            out.append({"id": f.get("id"), "key": key, "why": f"came back after fix of {f.get('prior_id') or key}"})
        elif key in failed_before:
            out.append({"id": f.get("id"), "key": key, "why": "a fix in an earlier run did not hold"})
    return out


def diagnose(reason, threads):
    """Fix problem or design problem, with the evidence for the call."""
    if reason == "gate_held":
        return "external", "no blocking findings; the gate held it"
    came_back = [t for t in threads if t.get("returned")]
    if came_back:
        names = ", ".join(t["ids"][-1] for t in came_back)
        return "design", f"{names} came back after a fix, so patching the same spot has already failed"
    first_round = min((t["rounds"][0] for t in threads), default=None)
    late = [t for t in threads if t["open"] and t["rounds"][0] != first_round]
    if late:
        names = ", ".join(t["ids"][-1] for t in late)
        return "fix", f"{names} first appeared after an earlier fix, so the fixes are adding problems"
    return "fix", "open findings have had at most one attempt each"


def build_entry(*, repository, pr, run_id, reason, reviews, fixes=(), gate=None,
                diagnosis=None, note=None, now=None):
    if reason not in REASONS:
        raise ValueError(f"reason must be one of {', '.join(REASONS)}")
    if not reviews:
        raise ValueError("a stop record needs at least one review report")
    last = reviews[-1]
    threads = build_threads(list(reviews), list(fixes))
    auto_diagnosis, auto_note = diagnose(reason, threads)
    if diagnosis is not None and diagnosis not in DIAGNOSES:
        raise ValueError(f"diagnosis must be one of {', '.join(DIAGNOSES)}")
    entry = {
        "schema": SCHEMA,
        "repository": repository,
        "pr": pr,
        "run_id": run_id,
        "stopped_at": (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "head_sha": last["head_sha"],
        "base_ref": last["base_ref"],
        "base_sha": last["base_sha"],
        "round": last.get("round"),
        "reason": reason,
        "diagnosis": diagnosis or auto_diagnosis,
        "diagnosis_note": note or auto_note,
        "findings": [{k: t[k] for k in ("key", "ids", "severity", "file", "finding", "evidence",
                                         "evidence_detail", "attempts", "returned", "open") if k in t}
                     for t in threads],
    }
    if gate:
        entry["gate_reasons"] = list(gate.get("reasons", []))
        # Keep a passing review so an unchanged PR can be re-gated without paying for a new one.
        if reason == "gate_held" and last.get("verdict") == "pass" and not blocking(last):
            entry["review"] = last
    return entry


def repeats_last_hold(entry, plan_result):
    """True when a gate hold says nothing the PR's last record didn't: same head, base and reasons.
    The local record is still written; only the duplicate PR comment is skipped."""
    latest = plan_result.get("latest") or {}
    return (entry["reason"] == "gate_held" and plan_result.get("action") == "gate"
            and latest.get("reason") == "gate_held"
            and sorted(latest.get("gate_reasons") or []) == sorted(entry.get("gate_reasons") or []))


def check_entry(entry):
    """Problems with a parsed record; empty means usable."""
    if not isinstance(entry, dict) or entry.get("schema") != SCHEMA:
        return ["not a stop record"]
    problems = []
    if not isinstance(entry.get("pr"), int):
        problems.append("`pr` is not an integer")
    for key in ("head_sha", "base_sha"):
        if not isinstance(entry.get(key), str) or not SHA.fullmatch(entry[key]):
            problems.append(f"`{key}` is not a full SHA")
    if entry.get("reason") not in REASONS:
        problems.append("unknown `reason`")
    if entry.get("diagnosis") not in DIAGNOSES:
        problems.append("unknown `diagnosis`")
    if not isinstance(entry.get("findings"), list) or not all(
            isinstance(f, dict) and isinstance(f.get("key"), str) and isinstance(f.get("attempts", []), list)
            for f in entry["findings"]):
        problems.append("`findings` is malformed")
    return problems


def cell(text, limit=140):
    text = re.sub(r"\s+", " ", str(text)).strip()
    text = text if len(text) <= limit else text[:limit - 1] + "…"
    return text.replace("|", "\\|").replace("<", "&lt;").replace(">", "&gt;")


COMMENT_LIMIT = 60000  # GitHub refuses comments over 65,536 characters


def fit_for_comment(entry):
    """Shrink a record that would overflow a GitHub comment: drop the reusable review first
    (the next run then reviews again), then shorten free text. Keys and attempts always stay."""
    if len(render_comment(entry)) <= COMMENT_LIMIT:
        return entry
    entry = {k: v for k, v in entry.items() if k != "review"}
    for limit in (300, 120, 40):
        if len(render_comment(entry)) <= COMMENT_LIMIT:
            break
        entry = json.loads(json.dumps(entry))
        for f in entry["findings"]:
            f["finding"] = f["finding"][:limit]
            f.pop("evidence_detail", None)
            for a in f["attempts"]:
                a["note"] = a["note"][:limit]
                if "approach" in a:
                    a["approach"] = a["approach"][:limit]
    return entry


def render_comment(entry):
    """The PR comment: a short human summary, then the machine record on one marker line."""
    lines = [
        f"**PR graph stopped this PR** in run `{entry['run_id']}`, round {entry['round']}, "
        f"head `{entry['head_sha'][:7]}`.",
        "",
        f"Why: {REASON_TEXT[entry['reason']]}. This {DIAGNOSIS_TEXT[entry['diagnosis']]} "
        f"({cell(entry['diagnosis_note'], 300)}).",
    ]
    if entry["findings"]:
        lines += ["", "| Finding | Severity | Backed by | File | Fix attempts | Still open |",
                  "| --- | --- | --- | --- | --- | --- |"]
        for f in entry["findings"]:
            tries = "; ".join(f"r{a['round']} {a['status']}" + (f" {a['commit'][:7]}" if a.get("commit") else "")
                              for a in f.get("attempts", [])) or "none"
            if f.get("returned"):
                tries += " (came back)"
            lines.append(f"| {cell(f['ids'][-1] + ': ' + f['finding'])} | {f['severity']} | {f.get('evidence', 'unstated')} "
                         f"| {cell(f['file'], 80)} | {cell(tries)} | {'yes' if f.get('open') else 'no'} |")
    if entry.get("gate_reasons"):
        lines += ["", "Gate reasons: " + cell("; ".join(entry["gate_reasons"]), 600)]
    nxt = {
        "recurring_finding": "Rework the design, push it, then remove `needs-redesign`.",
        "round_limit": "Push a change that settles the open findings, then remove `needs-owner`.",
        "escalated": "Settle the escalated items, then remove `needs-owner`.",
        "gate_held": "Clear the gate reasons. The next run re-gates this head without a new review if nothing else moved.",
    }[entry["reason"]]
    lines += ["", nxt + " The next run reads this record first and won't repeat these attempts.", ""]
    payload = base64.b64encode(json.dumps(entry, separators=(",", ":")).encode()).decode()
    lines.append(f"<!-- pr-graph:stop-record@1 {payload} -->")
    return "\n".join(lines)


def parse_comments(comments, repository, pr, trusted):
    """Stop records from PR comments, oldest first. Untrusted authors and malformed records are skipped."""
    trusted = {t.casefold() for t in trusted}
    records = []
    for c in sorted(comments, key=lambda c: (c.get("created_at", ""), c.get("id", 0))):
        login = ((c.get("user") or {}).get("login") or "").casefold()
        match = MARKER.search(c.get("body") or "")
        if not match or login not in trusted:
            continue
        try:
            entry = json.loads(base64.b64decode(match.group(1), validate=True))
        except (ValueError, json.JSONDecodeError):
            continue
        if check_entry(entry) or entry["pr"] != pr or str(entry.get("repository", "")).casefold() != repository.casefold():
            continue
        records.append(entry)
    return records


def merge_known(records):
    """Every finding the records name, keyed, with all of its attempts across runs."""
    known = {}
    for entry in records:
        for f in entry["findings"]:
            k = known.setdefault(f["key"], {"key": f["key"], "attempts": [], "stops": 0})
            k.update({x: f[x] for x in ("severity", "file", "finding", "evidence") if x in f})
            k["attempts"] += [dict(a, run_id=entry.get("run_id")) for a in f.get("attempts", [])]
            k["returned"] = k.get("returned", False) or bool(f.get("returned"))
            k["stops"] += 1
    return list(known.values())


def plan(records, head_sha, base_ref, base_sha):
    """What the next run should do with this PR, from its stop records."""
    if not records:
        return {"action": "review", "start_round": 1, "known": [], "records": 0}
    latest = records[-1]
    same = (latest["head_sha"], latest.get("base_ref"), latest["base_sha"]) == (head_sha, base_ref, base_sha)
    out = {"records": len(records), "latest": {k: latest.get(k) for k in
                                                ("run_id", "stopped_at", "reason", "diagnosis",
                                                 "diagnosis_note", "gate_reasons")}}
    if same and latest["reason"] in NEEDS_HUMAN:
        return dict(out, action="skip", why=f"unchanged since the stop in run {latest.get('run_id')}: "
                                              f"{REASON_TEXT[latest['reason']]}; push a change first")
    review = latest.get("review")
    if same and latest["reason"] == "gate_held" and isinstance(review, dict) and not blocking(review) \
            and (review.get("head_sha"), review.get("base_ref"), review.get("base_sha")) == (head_sha, base_ref, base_sha):
        return dict(out, action="gate", review=review)
    return dict(out, action="review", start_round=1, known=merge_known(records))


# ---- GitHub side -----------------------------------------------------------------------------

def target_repo(arg):
    repo = arg or os.environ.get("GITHUB_REPOSITORY") or cli(
        "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner")
    if not REPOSITORY.fullmatch(repo) or repo.split("/")[1] in {".", ".."}:
        raise GateError("invalid repository; expected OWNER/REPO")
    return repo


def trusted_authors(repo, base_sha, extra):
    names = set(extra or ())
    try:
        names.add(cli("api", "user", "--jq", ".login"))
    except GateError:
        pass  # an App installation token has no user; list the app's bot login in record_authors
    authors = merge_gate.read_policy(repo, base_sha).get("record_authors", [])
    if not isinstance(authors, list) or not all(isinstance(a, str) for a in authors):
        raise GateError("record_authors must be a list of GitHub logins")
    names.update(authors)
    return {n for n in names if n}


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def cmd_plan(args):
    repo = target_repo(args.repo)
    pr = gh(f"repos/{repo}/pulls/{args.pr}")
    head, base_ref, base_sha = pr["head"]["sha"], pr["base"]["ref"], pr["base"]["sha"]
    trusted = trusted_authors(repo, base_sha, args.trusted_author)
    records = parse_comments(paged(f"repos/{repo}/issues/{args.pr}/comments"), repo, args.pr, trusted)
    result = dict(plan(records, head, base_ref, base_sha), pr=args.pr, repository=repo,
                  trusted_authors=sorted(trusted))
    text = json.dumps(result, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


def cmd_returned(args):
    known = load_json(args.plan).get("known", []) if args.plan else []
    found = returned_findings(load_json(args.review),
                              load_json(args.previous) if args.previous else None,
                              load_json(args.fix) if args.fix else None, known)
    print(json.dumps({"returned": found}, indent=2))
    return 1 if found else 0


def cmd_write(args):
    repo = target_repo(args.repo)
    reviews = sorted((load_json(p) for p in args.reviews), key=lambda r: r.get("round", 0))
    # A run that stopped before its fixer ran has no fix report for that round; a shell glob that
    # matched nothing arrives as its own pattern. Neither is an error.
    fixes = [load_json(p) for p in args.fixes or () if Path(p).is_file()]
    entry = build_entry(repository=repo, pr=args.pr, run_id=args.run_id, reason=args.reason,
                        reviews=reviews, fixes=fixes, gate=load_json(args.gate) if args.gate else None,
                        diagnosis=args.diagnosis, note=args.note)
    problems = check_entry(entry)
    if problems:
        raise GateError("built an invalid record: " + "; ".join(problems))
    Path(args.out).write_text(json.dumps(entry, indent=2) + "\n", encoding="utf-8")
    result = {"out": args.out, "reason": entry["reason"], "diagnosis": entry["diagnosis"], "posted": False}
    if args.post:
        if repeats_last_hold(entry, load_json(args.plan) if args.plan else {}):
            result["skipped_post"] = "same head and base as the last gate hold; no new comment"
        else:
            body = render_comment(fit_for_comment(entry))
            posted = gh(f"repos/{repo}/issues/{args.pr}/comments", method="POST", fields={"body": body})
            result.update(posted=True, comment=posted.get("html_url"))
    print(json.dumps(result, indent=2))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("plan", help="read the PR's stop records and say what this run should do")
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--repo")
    p.add_argument("--trusted-author", action="append", help="also trust records from this login")
    p.add_argument("--out")
    p.set_defaults(run=cmd_plan)

    p = sub.add_parser("returned", help="list blocking findings that came back after a fix")
    p.add_argument("--review", required=True)
    p.add_argument("--previous", help="the previous round's review-report.json")
    p.add_argument("--fix", help="the previous round's fix-report.json")
    p.add_argument("--plan", help="this PR's plan.json, to catch fixes that failed in earlier runs")
    p.set_defaults(run=cmd_returned)

    p = sub.add_parser("write", help="build a stop record and, with --post, add it to the PR")
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--repo")
    p.add_argument("--run-id", required=True)
    p.add_argument("--reason", required=True, choices=REASONS)
    p.add_argument("--diagnosis", choices=DIAGNOSES, help="override the computed diagnosis")
    p.add_argument("--note", help="one line on why, when overriding the diagnosis")
    p.add_argument("--reviews", nargs="+", required=True, help="this run's review reports for the PR")
    p.add_argument("--fixes", nargs="*", help="this run's fix reports for the PR")
    p.add_argument("--gate", help="merge_gate.py's JSON verdict, for a gate hold")
    p.add_argument("--plan", help="this run's plan.json for the PR")
    p.add_argument("--out", required=True)
    p.add_argument("--post", action="store_true", help="add the record to the PR as a new comment")
    p.set_defaults(run=cmd_write)

    args = ap.parse_args(argv)
    try:
        return args.run(args)
    except (GateError, OSError, KeyError, TypeError, ValueError) as e:
        print(json.dumps({"error": str(e)}))
        return 2


if __name__ == "__main__":
    sys.exit(main())
