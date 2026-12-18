#!/usr/bin/env python3
"""No-token pre-pass for a pull request: secrets in its commits and lint on its new lines.

    python tools/pr-graph/pre_pass.py --base <base-sha> --head <head-sha> [--repo-dir .] [--format json|text|github]

It runs before any model reviews the PR and spends no tokens. Two checks:

- Secrets: gitleaks scans every commit in base..head, not only the final diff, because a key that
  a later commit deletes is still in the history. Any hit fails the check. It runs with a trusted
  config, so a `.gitleaks.toml`, `.gitleaksignore` or `gitleaks:allow` comment in the PR can't hide one.
- Lint: ruff checks the Python files the PR changes, ignoring the PR's ruff config and noqa comments, and keeps
  only hits on lines the PR adds. Lint is advisory unless a rule is listed in `blocking_rules`.

Output never includes a secret or the line it was on: only rule ID, file, line and commit. The
reviewer reads this output to skip exact duplicates, and still does its own security review.

Settings come from `.github/pr-graph.json` at the BASE commit, under "pre_pass":
    {"pre_pass": {"lint": true, "lint_rules": ["E722", ...], "blocking_rules": [], "include": [...], "exclude": [...]}}

The secret scan can't be turned off and can't be made advisory. If gitleaks is missing or fails,
the check exits 2, so a missing scan is never mistaken for a clean one. If ruff is missing, lint is
reported as not checked; that only fails the check when `blocking_rules` is non-empty.

Exit 0 = nothing blocking, 1 = a secret or a blocking lint rule fired, 2 = error or not checked.
Run it as a CI job (for example named `pre-pass`) and list that job in `required_checks`, so
merge_gate.py waits for it like any other required check.
"""
import argparse
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

DEFAULTS = {
    "lint": True,
    # bare except, mutable default, return/break in finally, unused variable, redefinition,
    # too complex, too many statements. Ruff's unreachable-code rule is still preview-only.
    "lint_rules": ["E722", "B006", "B012", "F841", "F811", "C901", "PLR0915"],
    "blocking_rules": [],
    "include": ["*.py", "*.pyi"],
    "exclude": ["*/vendor/*", "vendor/*", "*/third_party/*", "third_party/*"],
}
MAX_FILE_BYTES = 1_000_000
SHA = re.compile(r"^[0-9a-f]{7,40}$")
RULE = re.compile(r"^[A-Z]{1,4}[0-9]{1,4}$")
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
# gitleaks' own rules, with nothing the PR can add or allow-list.
TRUSTED_GITLEAKS_CONFIG = '[extend]\nuseDefault = true\n'


class PrePassError(Exception):
    pass


def git(repo_dir, *args):
    out = subprocess.run(["git", "-C", repo_dir, *args], capture_output=True)
    if out.returncode:
        raise PrePassError(f"git {' '.join(args)} failed: {out.stderr.decode(errors='replace').strip()}")
    return out.stdout


def added_lines(diff_text):
    """{path: set(added line numbers at head)} from a `git diff --unified=0` patch."""
    added, path, line = {}, None, 0
    for raw in diff_text.splitlines():
        if raw.startswith("+++ "):
            target = raw[4:]
            path = target[2:] if target.startswith("b/") else None
            continue
        match = HUNK.match(raw)
        if match:
            line = int(match.group(1))
            continue
        if path is None or raw.startswith(("--- ", "\\")):
            continue
        if raw.startswith("+"):
            added.setdefault(path, set()).add(line)
            line += 1
        elif raw.startswith(" "):
            line += 1
    return added


def wanted(path, settings):
    if not any(fnmatch.fnmatch(path, pat) or fnmatch.fnmatch(path.rsplit("/", 1)[-1], pat)
               for pat in settings["include"]):
        return False
    return not any(fnmatch.fnmatch(path, pat) for pat in settings["exclude"])


def load_settings(repo_dir, base):
    settings = {k: (list(v) if isinstance(v, list) else v) for k, v in DEFAULTS.items()}
    try:
        raw = git(repo_dir, "show", f"{base}:.github/pr-graph.json")
    except PrePassError:
        return settings
    policy = json.loads(raw)
    custom = policy.get("pre_pass", {}) if isinstance(policy, dict) else {}
    if not isinstance(custom, dict):
        raise PrePassError("pre_pass in .github/pr-graph.json must be an object")
    for key, value in custom.items():
        if key not in DEFAULTS:
            raise PrePassError(f"unknown pre_pass setting `{key}`")
        if type(value) is not type(DEFAULTS[key]):
            raise PrePassError(f"pre_pass.{key} has the wrong type")
        if isinstance(value, list) and not all(isinstance(v, str) for v in value):
            raise PrePassError(f"pre_pass.{key} must be a list of strings")
        settings[key] = value
    check_rules(settings)
    return settings


def check_rules(settings):
    for key in ("lint_rules", "blocking_rules"):
        bad = [r for r in settings[key] if not RULE.fullmatch(r)]
        if bad:
            raise PrePassError(f"pre_pass.{key} has invalid rule codes: {', '.join(bad)}")
    missing = [r for r in settings["blocking_rules"] if r not in settings["lint_rules"]]
    if missing:
        raise PrePassError(f"pre_pass.blocking_rules must also be in lint_rules: {', '.join(missing)}")
    if settings["blocking_rules"] and not settings["lint"]:
        raise PrePassError("pre_pass.blocking_rules needs lint enabled")


def parse_gitleaks(report):
    """Redacted secret findings from a gitleaks JSON report. Keeps no secret or matched text."""
    if not isinstance(report, list):
        raise PrePassError("gitleaks report is not a list")
    out = []
    for item in report:
        if not isinstance(item, dict):
            raise PrePassError("gitleaks report entry is not an object")
        out.append({
            "rule": str(item.get("RuleID", "unknown")),
            "file": str(item.get("File", "")),
            "line": item.get("StartLine") if isinstance(item.get("StartLine"), int) else None,
            "commit": str(item.get("Commit", ""))[:12],
        })
    out.sort(key=lambda f: (f["file"], f["line"] or 0, f["rule"], f["commit"]))
    return out


def parse_ruff(report, root, added, blocking):
    """Lint findings on lines the PR adds, from a ruff JSON report run under `root`."""
    if not isinstance(report, list):
        raise PrePassError("ruff report is not a list")
    out = []
    for item in report:
        name = os.path.relpath(item.get("filename", ""), root).replace(os.sep, "/")
        row = (item.get("location") or {}).get("row")
        code = item.get("code")
        if not code or row not in added.get(name, ()):
            continue
        out.append({"rule": code, "file": name, "line": row, "message": item.get("message", ""),
                    "blocking": code in blocking})
    out.sort(key=lambda f: (f["file"], f["line"], f["rule"]))
    return out


def run_gitleaks(repo_dir, base, head, tool):
    with tempfile.TemporaryDirectory() as tmp:
        config = os.path.join(tmp, "gitleaks.toml")
        report = os.path.join(tmp, "report.json")
        empty = os.path.join(tmp, "no-ignores")
        os.mkdir(empty)
        with open(config, "w") as fh:
            fh.write(TRUSTED_GITLEAKS_CONFIG)
        cmd = [tool, "git", "--no-banner", "--redact", "--log-opts", f"{base}..{head}",
               "--config", config, "--gitleaks-ignore-path", empty, "--ignore-gitleaks-allow",
               "--report-format", "json", "--report-path", report, "--exit-code", "0", repo_dir]
        out = subprocess.run(cmd, capture_output=True, env={**os.environ, "GITLEAKS_CONFIG": config})
        if out.returncode:
            # gitleaks' log may quote what it matched, so only the exit code is reported.
            raise PrePassError(f"gitleaks failed with exit code {out.returncode}; secret scan not checked")
        try:
            with open(report) as fh:
                return parse_gitleaks(json.load(fh))
        except (OSError, json.JSONDecodeError) as e:
            raise PrePassError(f"gitleaks wrote no readable report ({type(e).__name__}); secret scan not checked")


def run_ruff(repo_dir, head, added, settings, tool):
    """Copies the changed files at head into a scratch folder and lints them there."""
    with tempfile.TemporaryDirectory() as tmp:
        written = 0
        for path in sorted(added):
            try:
                size = int(git(repo_dir, "cat-file", "-s", f"{head}:{path}").strip())
            except (PrePassError, ValueError):
                continue
            if size > MAX_FILE_BYTES:
                continue
            target = os.path.join(tmp, *path.split("/"))
            if not os.path.realpath(target).startswith(os.path.realpath(tmp) + os.sep):
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as fh:
                fh.write(git(repo_dir, "show", f"{head}:{path}"))
            written += 1
        if not written:
            return []
        cmd = [tool, "check", "--isolated", "--ignore-noqa", "--no-cache", "--exit-zero", "--output-format", "json",
               "--select", ",".join(settings["lint_rules"]), tmp]
        out = subprocess.run(cmd, capture_output=True)
        if out.returncode:
            raise PrePassError(f"ruff failed: {out.stderr.decode(errors='replace').strip()[:300]}")
        try:
            report = json.loads(out.stdout or b"[]")
        except json.JSONDecodeError:
            raise PrePassError("ruff wrote unreadable JSON")
        return parse_ruff(report, tmp, added, set(settings["blocking_rules"]))


def scan(repo_dir, base, head, settings, gitleaks="gitleaks", ruff="ruff"):
    for sha in (base, head):
        if not SHA.fullmatch(sha):
            raise PrePassError(f"not a commit SHA: {sha}")
    gitleaks_path = shutil.which(gitleaks)
    if not gitleaks_path:
        raise PrePassError("gitleaks is not installed; secret scan not checked")
    secrets = run_gitleaks(repo_dir, base, head, gitleaks_path)

    lint = {"checked": False, "reason": "disabled in policy", "findings": []}
    if settings["lint"]:
        diff = git(repo_dir, "diff", "--unified=0", "--no-color", "--no-ext-diff", "--diff-filter=AMR",
                   f"{base}...{head}").decode(errors="replace")
        added = {p: lines for p, lines in added_lines(diff).items() if wanted(p, settings)}
        ruff_path = shutil.which(ruff)
        if not ruff_path:
            lint = {"checked": False, "reason": "ruff is not installed", "findings": []}
        else:
            lint = {"checked": True, "files": len(added), "rules": settings["lint_rules"],
                    "findings": run_ruff(repo_dir, head, added, settings, ruff_path)}
    return {"base": base, "head": head, "secrets": secrets, "lint": lint,
            "blocking_rules": settings["blocking_rules"]}


def outcome(result):
    """0 nothing blocking, 1 blocking finding, 2 a blocking check could not run."""
    if result["secrets"] or any(f["blocking"] for f in result["lint"]["findings"]):
        return 1
    if result["blocking_rules"] and not result["lint"]["checked"]:
        return 2
    return 0


def render(result, fmt):
    if fmt == "json":
        return json.dumps(result, indent=2)
    lines = []
    for s in result["secrets"]:
        where = f"{s['file']}:{s['line']}" if s["line"] else s["file"]
        text = f"Possible secret ({s['rule']}) at {where} in commit {s['commit']}"
        if fmt == "github":
            loc = f"file={s['file']}" + (f",line={s['line']}" if s["line"] else "")
            lines.append(f"::error {loc},title=Secret in commit history::{text}. "
                         "Rotate it, then remove it from every commit in the PR.")
        else:
            lines.append(text)
    for f in result["lint"]["findings"]:
        text = f"{f['rule']} at {f['file']}:{f['line']}: {f['message']}"
        if fmt == "github":
            level = "error" if f["blocking"] else "warning"
            lines.append(f"::{level} file={f['file']},line={f['line']},title={f['rule']}::{f['message']}")
        else:
            lines.append(text + (" (blocking)" if f["blocking"] else ""))
    lint = result["lint"]
    lint_note = (f"{len(lint['findings'])} lint finding(s) on new lines in {lint['files']} file(s)"
                 if lint["checked"] else f"lint not checked ({lint['reason']})")
    lines.append(f"{len(result['secrets'])} possible secret(s) in {result['base'][:7]}..{result['head'][:7]}; "
                 f"{lint_note}.")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--base", required=True, help="the PR's base commit SHA")
    ap.add_argument("--head", required=True, help="the PR's head commit SHA")
    ap.add_argument("--repo-dir", default=".", help="a git checkout that has both commits and the history between them")
    ap.add_argument("--format", choices=("json", "text", "github"), default="text")
    args = ap.parse_args(argv)
    try:
        settings = load_settings(args.repo_dir, args.base)
        result = scan(args.repo_dir, args.base, args.head, settings)
    except (PrePassError, ValueError, json.JSONDecodeError) as e:
        print(json.dumps({"error": str(e)}))
        return 2
    print(render(result, args.format))
    return outcome(result)


if __name__ == "__main__":
    sys.exit(main())
