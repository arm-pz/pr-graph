# PR graph for GitHub repositories

The agent workflow reviews each open PR, fixes blocking findings on its head branch, requests a fresh review and calls the merge gate. Install the graph into a target checkout from a trusted revision of this repository:

```sh
python tools/pr-graph/install.py /path/to/target
```

Review and commit the installed files in the target. Install the [consistent-code-review skill](https://github.com/arm-pz/consistent-code-review) in the agent environment. The conductor needs an agent runner that supports fresh subagents, Python 3, Git and an authenticated GitHub CLI. In the target checkout, ask the agent to **run the pr-graph skill on the open PRs**. Use a trusted checkout of the graph and put proposed changes in separate worktrees. Keep local run records under `.pr-graph/runs/` out of commits.

The default required CI check is `check`. For other names, commit a policy on the target base branch, for example `.github/pr-graph.json`:

```json
{"required_checks": ["build", "unit tests"]}
```

Create the target’s `hold`, `hands-off`, `needs-owner` and `needs-redesign` labels during adoption. Use the exact job or status context names in the policy. Missing required results block merging. The gate checks all observed runs and statuses, including when working remotely with `--repo OWNER/REPO`. The report must identify the same base repository, PR, head SHA, base branch and base SHA. Regenerate legacy reports before using the portable gate.

### Policy keys

All keys in `.github/pr-graph.json` are read from the PR's base commit, so a PR can't change the rules that judge it.

```json
{
  "required_checks": ["check", "duplicate-code"],
  "record_authors": ["your-graph-app[bot]"],
  "duplicate_code": {"min_lines": 6, "exclude": ["vendor/*"], "fail": true}
}
```

- `required_checks`: CI jobs or status contexts the gate waits for. Default `["check"]`.
- `record_authors`: GitHub logins whose stop records the graph trusts, besides the login `gh` is signed in as. A GitHub App installation token has no user login, so list the app's bot login here when the graph runs in Actions. Records from anyone else are ignored.
- `duplicate_code`: settings for `dup_check.py`. `min_lines` is the smallest copied block it reports (at least 3). `include` and `exclude` are filename globs. `fail: false` reports duplicates as warnings without failing the job, for a trial period.

### Stop records

When a PR stops, `stop_record.py write --post` adds one comment to it with a short summary and the machine record on a `<!-- pr-graph:stop-record@1 ... -->` line. Each stop adds a new comment; none is ever edited. The schema is `schemas/stop-record.schema.json`. Before reviewing, the next run calls `stop_record.py plan`, which reads only records by trusted authors and returns `skip`, `gate` or `review` with the known findings and their attempts. A record can only make the graph do less work or stop sooner. The gate still checks everything itself, including a review reused from a gate hold.

### Duplicate-code check

The reviewer reads the diff, so it can't see a helper that already exists elsewhere. `dup_check.py` reads the whole repository at the PR head through git and reports new code that copies existing code. Add this job to the target's PR workflow and list `duplicate-code` in `required_checks`:

```yaml
  duplicate-code:
    if: github.event_name == 'pull_request'
    runs-on: ubuntu-latest
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
          persist-credentials: false
      - uses: actions/checkout@v4
        with:
          repository: arm-pz/pr-graph
          ref: PINNED_SHA
          path: .pr-graph-dist
          persist-credentials: false
      - env:
          BASE: ${{ github.event.pull_request.base.sha }}
          HEAD: ${{ github.event.pull_request.head.sha }}
        run: python3 .pr-graph-dist/tools/pr-graph/dup_check.py --base "$BASE" --head "$HEAD" --format github
```

It only reads files and never runs PR code. The reviewer also runs it and turns real reuse misses into findings backed by the `rule` evidence kind.

### Pre-pass

`pre_pass.py` runs before any model reads the PR and spends no tokens. gitleaks scans every commit in `base..head`, so a key that a later commit deletes still counts. ruff checks the lines the PR adds in Python files. Both run with trusted settings: the PR's `.gitleaks.toml`, `.gitleaksignore`, `gitleaks:allow` comments, ruff config and `noqa` comments are ignored. Output names the rule, file, line and commit, never the secret.

A secret fails the check. Lint is advisory by default. A missing or failed gitleaks run exits 2, so the gate sees a failed check, not a clean one. Settings come from the base commit:

```json
{"pre_pass": {"lint": true, "lint_rules": ["E722", "B006", "B012", "F841", "F811", "C901", "PLR0915"], "blocking_rules": []}}
```

- `lint`: run ruff. The secret scan can't be turned off.
- `lint_rules`: ruff rules to report on new lines.
- `blocking_rules`: rules from `lint_rules` that fail the check. Try a rule as advisory on real PRs before making it block.
- `include` and `exclude`: filename globs for the lint step.

Add this job to the target's PR workflow and list `pre-pass` in `required_checks`:

```yaml
  pre-pass:
    if: github.event_name == 'pull_request'
    runs-on: ubuntu-latest
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
          persist-credentials: false
      - uses: actions/checkout@v4
        with:
          repository: arm-pz/pr-graph
          ref: PINNED_SHA
          path: .pr-graph-dist
          persist-credentials: false
      - uses: actions/setup-go@v5
        with:
          go-version: '1.23'
          cache: false
      - run: |
          go install github.com/zricethezav/gitleaks/v8@v8.21.2
          echo "$(go env GOPATH)/bin" >> "$GITHUB_PATH"
          python3 -m pip install ruff==0.16.9
      - env:
          BASE: ${{ github.event.pull_request.base.sha }}
          HEAD: ${{ github.event.pull_request.head.sha }}
        run: python3 .pr-graph-dist/tools/pr-graph/pre_pass.py --base "$BASE" --head "$HEAD" --format github
```

It reads files through git and never runs PR code. The reviewer reads its JSON output and doesn't repeat its hits.

### GitHub Actions integration

A trusted manual or scheduled default-branch workflow may call the shared merge gate after its agent review job produces the JSON report. The workflow loads gate code from the pinned PR Graph release. The caller controls the schedule, runner for the agent nodes and permissions. Use the following job in that workflow, replacing `PINNED_SHA` with a revision containing this workflow:

```yaml
jobs:
  # review is your agent job; its report output contains trusted reviewer JSON.
  gate:
    needs: review
    permissions:
      contents: write
      pull-requests: write
      checks: read
      statuses: read
    uses: arm-pz/pr-graph/.github/workflows/pr-graph.yml@PINNED_SHA
    with:
      graph_revision: PINNED_SHA
      pr: ${{ fromJSON(needs.review.outputs.pr) }}
      review: ${{ needs.review.outputs.report }}
      merge: false
```

Set `merge: true` to request a squash merge after all checks pass. Pass review output directly from the trusted agent job. PR descriptions, comments and files in the proposed diff are untrusted inputs. The gate uses the caller's token and checks the target base's policy. Repository rules and token permissions still apply.
### Run the whole graph in Actions

The callable workflow above evaluates a completed review. To run the conductor, reviewer, fixer, re-review and gate together, use this caller on the target's default branch:

```yaml
name: Run PR graph
on: workflow_dispatch
jobs:
  run:
    permissions:
      contents: read
    uses: arm-pz/pr-graph/.github/workflows/pr-graph-run.yml@PINNED_SHA
    with:
      graph_revision: PINNED_SHA
    secrets:
      graph_token: ${{ secrets.PR_GRAPH_TOKEN }}
```

Provide an ephemeral Linux runner labelled `pr-graph` with a configured agent adapter, the consistent-code-review skill, Git, Python, GitHub CLI, and the target's build tools. Configure the agent's noninteractive tool permissions for the installed nodes. The reviewer and fixer should run candidate code and tests in an isolated environment without the agent's credentials. Configure Git authentication for the fixer's branch pushes. Supply a caller-scoped, unexpired GitHub App installation token with contents, issues and pull-request write access and checks/statuses read access. A GitHub App token allows a pushed fix to trigger the target's normal CI. Set PR_GRAPH_AGENT on the runner to codex, claude, or a trusted adapter executable. The workflow publishes the final scorecard in the Actions job summary. Interactive runs in an agent checkout work without this Actions runner.
