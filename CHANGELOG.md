# Changelog

## 0.2.0 (unreleased)
- Stop record: when a PR stops (round limit, escalation, gate hold, or a finding that came back), `stop_record.py` adds an append-only record to the PR with the blocking findings, every fix attempt and a fix-or-design diagnosis. The next run reads it first: it skips an unchanged PR that needs a human, re-gates an unchanged PR the gate held without a new review, and otherwise passes earlier attempts to the reviewer and fixer.
- Early stop: a blocking finding that comes back after the fixer reported it fixed labels the PR `needs-redesign` and stops, instead of spending another round. The gate blocks `needs-redesign` like `needs-owner`.
- Evidence: every finding records what backs it (`test`, `rule` or `judgement`). The gate still blocks every CRITICAL and HIGH finding, and now reports blocking findings grouped by evidence for the scorecard.
- Duplicate-code check: `dup_check.py` finds new code that copies code elsewhere in the repository. It runs as a `duplicate-code` CI job that the gate waits for when `required_checks` lists it, and the reviewer uses its output.
- No-token pre-pass (#3, suggested by Benjamin Fisher on X): `pre_pass.py` runs gitleaks over every commit in the PR and ruff on the lines it adds, before any model review. It runs as a required `pre-pass` CI job. A secret fails it and the gate blocks, whatever the review says; a missing or failed scan counts as not checked, never clean. Lint is advisory unless the base policy lists rules in `pre_pass.blocking_rules`. The PR's own gitleaks and ruff config, allow comments and noqa comments are ignored, and no secret value reaches the output. The reviewer skips exact duplicates of its hits but keeps its own security check.
- `.github/pr-graph.json` may now hold `record_authors` and `duplicate_code` without `required_checks`; `required_checks` still defaults to `check`.
- Vendors address-findings 0.3.0 (earlier attempts, test-backed findings, `approach` per result).
- Tests: gate, stop-record and duplicate-check unit tests (51 pass locally). Conductor and agent prompt changes are reviewed-only, not run in a live graph.

## 0.1.0 (2026-11-24)
- First tagged release of the PR Graph distribution: pr-graph conductor skill, address-findings fixer variant, reviewer and fixer agents, merge_gate.py, schemas, reusable workflows, Codex and Claude adapters.
- Description of the pr-graph skill now also covers "which PRs are held" and "scorecard" requests.
- Tests: 0 pass, 0 fail, 11 reviewed-only (description read-through; 2 cases failed before the description change and passed after), 0 not run. Gate unit tests: see CI.
