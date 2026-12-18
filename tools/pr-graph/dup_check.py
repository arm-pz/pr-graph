#!/usr/bin/env python3
"""Repo-wide duplicate-code check for a pull request: does new code copy something that already exists?

    python tools/pr-graph/dup_check.py --base <base-sha> --head <head-sha> [--repo-dir .] [--format json|text|github]

A reviewer reads the diff, so it can't see a helper that already lives elsewhere in the repository.
This check can. It takes every line the PR adds, slides a window of `min_lines` meaningful lines
over the new code, and looks for the same window anywhere in the repository at the head commit.
Whitespace, blank lines, comment-only lines, imports and lone brackets are ignored, so reformatted
copies still match.

It reads the code through git (`git diff`, `git ls-tree`, `git show`) and never runs it.

Settings come from `.github/pr-graph.json` at the BASE commit, under "duplicate_code":
    {"duplicate_code": {"min_lines": 6, "include": ["*.py", ...], "exclude": ["vendor/*"], "fail": true}}
`fail: false` reports duplicates without failing, for a trial period.

Exit 0 = no duplicates (or fail is false), 1 = duplicates found, 2 = error.
Run it as a CI job (for example named `duplicate-code`) and list that job in `required_checks`,
so merge_gate.py waits for it like any other required check.
"""
import argparse
import fnmatch
import hashlib
import json
import re
import subprocess
import sys

DEFAULTS = {
    "min_lines": 6,
    "include": ["*.py", "*.js", "*.mjs", "*.cjs", "*.ts", "*.tsx", "*.jsx", "*.go", "*.rs", "*.java",
                "*.kt", "*.cs", "*.rb", "*.php", "*.swift", "*.c", "*.h", "*.cc", "*.cpp", "*.hpp",
                "*.scala", "*.sh", "*.bash", "*.sql", "*.lua", "*.dart", "*.vue", "*.svelte"],
    "exclude": ["*.min.js", "*/vendor/*", "vendor/*", "*/node_modules/*", "node_modules/*",
                "*/dist/*", "dist/*", "*/third_party/*", "third_party/*"],
    "fail": True,
}
MAX_FILE_BYTES = 1_000_000
SHA = re.compile(r"^[0-9a-f]{7,40}$")
COMMENT = re.compile(r"^(#|//|/\*|\*|\*/|--|;|<!--)")
IMPORT = re.compile(r"^(import |from \S+ import |using |#include|require\(|package |use )")
TRIVIAL = re.compile(r"^[\s{}()\[\];,.:]*$|^(end|else|else:|try:|finally:|pass|return|break|continue|\}\s*else\s*\{)$")
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


class DupError(Exception):
    pass


def git(repo_dir, *args):
    out = subprocess.run(["git", "-C", repo_dir, *args], capture_output=True)
    if out.returncode:
        raise DupError(f"git {' '.join(args)} failed: {out.stderr.decode(errors='replace').strip()}")
    return out.stdout


def normalize(line):
    """A line's comparable form, or None if it carries no logic worth matching."""
    text = re.sub(r"\s+", " ", line).strip()
    if len(text) < 4 or COMMENT.match(text) or IMPORT.match(text) or TRIVIAL.match(text):
        return None
    return text


def wanted(path, settings):
    if not any(fnmatch.fnmatch(path, pat) or fnmatch.fnmatch(path.rsplit("/", 1)[-1], pat)
               for pat in settings["include"]):
        return False
    return not any(fnmatch.fnmatch(path, pat) for pat in settings["exclude"])


def meaningful(text):
    """[(normalized line, 1-based line number)] for the lines worth matching."""
    out = []
    for number, line in enumerate(text.splitlines(), 1):
        norm = normalize(line)
        if norm is not None:
            out.append((norm, number))
    return out


def windows(lines, size):
    """(hash, first line, last line) for each run of `size` consecutive meaningful lines."""
    for i in range(len(lines) - size + 1):
        chunk = lines[i:i + size]
        digest = hashlib.sha1("\n".join(n for n, _ in chunk).encode()).hexdigest()
        yield digest, chunk[0][1], chunk[-1][1]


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


def find_duplicates(files, added, size):
    """Pure core, tested without git.

    files: {path: text at head}. added: {path: set(line numbers the PR adds)}.
    Returns one entry per block of new code that copies code found elsewhere, with every place it
    copies. A match is `existing` unless it is itself new in this PR.
    """
    parsed = {path: meaningful(text) for path, text in files.items()}
    index = {}
    for path, lines in parsed.items():
        new = added.get(path, set())
        for i, (digest, start, end) in enumerate(windows(lines, size)):
            all_new = all(n in new for _, n in lines[i:i + size])
            index.setdefault(digest, []).append((path, start, end, all_new))

    hits = []
    for path in sorted(added):
        lines = parsed.get(path) or []
        current = None
        for i, (digest, start, end) in enumerate(windows(lines, size)):
            if not all(n in added[path] for _, n in lines[i:i + size]):
                current = None  # only windows made entirely of new lines
                continue
            others = [(p, s, e, all_new) for p, s, e, all_new in index[digest] if (p, s) != (path, start)]
            if not others:
                current = None
                continue
            if current is None:
                current = {"file": path, "lines": [start, end], "matches": []}
                hits.append(current)
            current["lines"][1] = end
            for p, s, e, all_new in others:
                # Windows slide one line at a time, so a longer copy shows up as overlapping matches.
                same = next((m for m in current["matches"] if m["file"] == p
                             and m["lines"][0] <= s <= m["lines"][1] + 1), None)
                if same:
                    same["lines"][1] = max(same["lines"][1], e)
                    same["existing"] = same["existing"] or not all_new
                else:
                    current["matches"].append({"file": p, "lines": [s, e], "existing": not all_new})
    return hits


def load_settings(repo_dir, base):
    settings = dict(DEFAULTS)
    try:
        raw = git(repo_dir, "show", f"{base}:.github/pr-graph.json")
    except DupError:
        return settings
    policy = json.loads(raw)
    custom = policy.get("duplicate_code", {}) if isinstance(policy, dict) else {}
    if not isinstance(custom, dict):
        raise DupError("duplicate_code in .github/pr-graph.json must be an object")
    for key, value in custom.items():
        if key not in DEFAULTS:
            raise DupError(f"unknown duplicate_code setting `{key}`")
        if type(value) is not type(DEFAULTS[key]):
            raise DupError(f"duplicate_code.{key} has the wrong type")
        settings[key] = value
    if settings["min_lines"] < 3:
        raise DupError("duplicate_code.min_lines must be at least 3")
    return settings


def scan(repo_dir, base, head, settings):
    for sha in (base, head):
        if not SHA.fullmatch(sha):
            raise DupError(f"not a commit SHA: {sha}")
    diff = git(repo_dir, "diff", "--unified=0", "--no-color", "--no-ext-diff", "--diff-filter=AMR",
               f"{base}...{head}").decode(errors="replace")
    added = {p: lines for p, lines in added_lines(diff).items() if wanted(p, settings)}
    files = {}
    if added:
        listing = git(repo_dir, "ls-tree", "-r", "-l", "-z", head).decode(errors="replace")
        for item in filter(None, listing.split("\0")):
            meta, path = item.split("\t", 1)
            _, kind, obj, size = meta.split()
            if kind != "blob" or size == "-" or int(size) > MAX_FILE_BYTES or not wanted(path, settings):
                continue
            data = git(repo_dir, "cat-file", "blob", obj)
            if b"\0" in data[:8000]:
                continue  # binary
            files[path] = data.decode("utf-8", errors="replace")
    hits = find_duplicates(files, added, settings["min_lines"])
    return {"base": base, "head": head, "min_lines": settings["min_lines"], "fail": settings["fail"],
            "files_scanned": len(files), "files_changed": len(added), "duplicates": hits}


def render(result, fmt):
    if fmt == "json":
        return json.dumps(result, indent=2)
    lines = []
    for hit in result["duplicates"]:
        where = ", ".join(f"{m['file']}:{m['lines'][0]}-{m['lines'][1]}"
                          + ("" if m["existing"] else " (also new in this PR)") for m in hit["matches"])
        text = f"New code at {hit['file']}:{hit['lines'][0]}-{hit['lines'][1]} duplicates {where}"
        if fmt == "github":
            level = "error" if result["fail"] else "warning"
            lines.append(f"::{level} file={hit['file']},line={hit['lines'][0]},endLine={hit['lines'][1]},"
                         f"title=Duplicate code::{text}. Reuse or extract the existing code.")
        else:
            lines.append(text)
    lines.append(f"{len(result['duplicates'])} duplicate block(s) in {result['files_changed']} changed file(s); "
                 f"scanned {result['files_scanned']} file(s), window {result['min_lines']} lines.")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--base", required=True, help="the PR's base commit SHA")
    ap.add_argument("--head", required=True, help="the PR's head commit SHA")
    ap.add_argument("--repo-dir", default=".", help="a git checkout that has both commits")
    ap.add_argument("--format", choices=("json", "text", "github"), default="text")
    ap.add_argument("--min-lines", type=int, help="override the window size from the policy")
    args = ap.parse_args(argv)
    try:
        settings = load_settings(args.repo_dir, args.base)
        if args.min_lines is not None:
            if args.min_lines < 3:
                raise DupError("--min-lines must be at least 3")
            settings["min_lines"] = args.min_lines
        result = scan(args.repo_dir, args.base, args.head, settings)
    except (DupError, ValueError, json.JSONDecodeError) as e:
        print(json.dumps({"error": str(e)}))
        return 2
    print(render(result, args.format))
    return 1 if result["duplicates"] and result["fail"] else 0


if __name__ == "__main__":
    sys.exit(main())
