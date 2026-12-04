# Pre-commit test harness

Before every commit, **if and only if the commit changes code**, run mutation, property-based and
fault-injection tests on the exact content being committed, write evidence for that change, and refuse
the commit unless every control passes. If the commit changes no code, skip — and record that it was
skipped, not passed.

Language-agnostic, Python standard library only, no third-party dependencies.

## What it does

```
git commit
    │
    ▼
.githooks/pre-commit  →  tools/harness/precommit.py
    │
    ├─ 1. digest    git write-tree — the id of the exact staged tree
    ├─ 2. trigger   staged source or test files?
    │                 NO  → evidence "SKIPPED — no code change", commit allowed
    └─ 3. YES → snapshot the STAGED tree into a temporary folder
                  ├─ mutation        score vs threshold
                  ├─ property-based  any counterexample?
                  ├─ fault injection any failing case?
                  └─ lint            optional: errors above the baseline?
                all PASS         → evidence, commit allowed
                any FAIL/BLOCKED → evidence, commit refused
```

| Staged change | Runs? | Mutation scope |
|---|---|---|
| Product source | yes | the changed source files |
| Test files only | yes | the full mutation command (the source set did not change) |
| Source + tests | yes | the changed source files |
| Docs, config, lockfiles only | no — SKIPPED evidence | — |
| Deletions only | no — SKIPPED evidence | — |

**The staged index is tested, not the working tree.** A commit contains what is staged; tests run on
the working tree can pass while the commit holds different content. The harness checks the staged files
out into a temporary folder and runs every control there, so the evidence describes the commit.

## Verdicts and exit codes

| Situation | Exit | Commit |
|---|---|---|
| No code change | 0 | allowed — evidence says SKIPPED |
| Every control PASS | 0 | allowed — evidence says PASS |
| Mutation score under the threshold | 1 | refused — surviving mutants listed |
| Property counterexample | 1 | refused — counterexample shown |
| Fault-injection failure | 1 | refused — failing case named |
| Lint above the baseline (optional control) | 1 | refused — new (file, rule) pairs listed |
| Missing command, no mutation tool, no report, stale report, zero tests, zero mutants | 2 | refused as **BLOCKED** |

**BLOCKED is not a pass.** It means a control reached no verdict. **SKIPPED is not a pass** either: no
control ran.

## Install

See [docs/install.md](docs/install.md). In short:

```bash
# 1. Put this folder on PATH (or call ./harness by its path).
# 2. In your project:
harness init                             # creates qa.config.yaml and .githooks/pre-commit
#    edit qa.config.yaml — one command per control
git config core.hooksPath .githooks      # turn the hook on for this clone
harness where                            # shows what is configured
```

## Commands

```
harness check                      judge the staged changes, exactly as the hook does
harness check --base <ref>         judge everything changed since <ref> (CI: a pull request)
harness evidence [<tree>]          show the latest evidence, or one staged tree's record
harness evidence --commit <tree>   stage that record so it goes into your next commit
harness init                       create qa.config.yaml and .githooks/pre-commit in this project
harness where                      show the kit folder, the project, and what is configured
harness selftest                   prove the harness can fail
```

On Windows, `harness.cmd` runs the same launcher under Git Bash from cmd or PowerShell.

## Configuration

`qa.config.yaml` in the project root: flat `dotted.key: value` text, one per line. A commented example
is in [examples/qa.config.example.yaml](examples/qa.config.example.yaml); every key is described in
[qa.config.schema.json](qa.config.schema.json).

The kit never names a tool. Each control runs the command you configure and reads back a standard
report: mutation-testing-report-schema JSON for mutation (Stryker, PIT and others write it), JUnit XML
for the property and fault-injection suites.

## Evidence

Every commit attempt writes a record, including a skip:

```
qa-evidence/<tree>.json     the record
qa-evidence/<tree>.md       the same, as a table
qa-evidence/latest.md       the most recent one
qa-evidence/logs/<tree>/    one log per control, plus a copy of each report it read
```

`<tree>` is `git write-tree` for the staged index, recorded as `inputDigest: git-tree:<tree>`.

Evidence is **untracked**: the hook never stages it, and the folder ignores itself. It is on disk but
not in git history. CI uploads `qa-evidence/` as an artifact — that is the durable copy.

## Bypasses

- `HARNESS_SKIP=1 git commit ...` — an explicit skip, for merge or rebase commits. It is recorded
  (`trigger: forced-skip`, overall SKIPPED) and is never a pass.
- `git commit --no-verify` — skips the hook entirely and writes nothing. **A hook is a convenience,
  not a control.** [.github/workflows/harness.yml](.github/workflows/harness.yml) runs the same check
  on every pull request; it only enforces once it is a required status check under branch protection.

## AI-driven ticket test (separate, advisory)

`harness ai-test <TICKET-ID>` has Claude Code run Playwright's own test agents: the Planner writes scenarios
from the ticket's acceptance criteria, the Generator writes the tests, Claude Code runs them, and the harness
gives the verdict per criterion from Playwright's result file. New tests count only after a person has added
them to git. It runs on the developer's Claude Code sign-in (no API key), by hand or, with
`harness.aiTest.onCommit: true`, in the commit hook after every script control passed.
`harness pr-record` runs `check` then `ai-test` on the committed branch and writes a record for the
pull request; `harness pr-verify` is the pipeline's check that the record belongs to that code.
See [docs/ai-test.md](docs/ai-test.md), including what is sent to the model provider.

## Layout

```
harness, harness.cmd         launcher (bash) and its Windows wrapper
.githooks/pre-commit         finds and runs tools/harness/precommit.py
.github/workflows/harness.yml  the CI backstop
tools/harness/
  precommit.py               trigger, staged snapshot, orchestration, exit code
  changed.py                 staged file list, source/test filter, input digest
  run_test_depth.py          the engine: mutation, property, fault, lint verdicts
  evidence.py                the evidence record (.json + .md, untracked)
  config.py                  flat key:value parser and required-key check
  lint_ratchet.py            the optional lint control
  test_test_depth.py         self-test: every engine verdict, made real
  test_precommit.py          self-test: the hook flow, through real `git commit`
  testkit.py                 fixtures shared by the self-tests
  ai_test.py                 `harness ai-test`: Claude Code + Playwright agents; verdict per criterion
  test_ai_test.py            self-test: ai-test and the hook, with a stand-in for `claude`
  pr_record.py               `harness pr-record` (developer) and `harness pr-verify` (pipeline)
  test_pr_record.py          self-test: stale, missing, failing or rewritten records are refused
tools/gates/
  harness.py                 the four exit codes (0 verified, 1 violated, 2 cannot run, 3 incomplete)
  check_mutation_applicability.py   what "product source" is; the mutation-tool preflight
  check_gates_test.py        self-test for that preflight
```

## Honest limits

- A pre-commit hook is **advisory**: `--no-verify` skips it. Only CI plus branch protection enforce.
- Evidence is **untracked**: it is not in git history and can be deleted. CI artifacts are the durable
  copy.
- Mutation measures the **tests' ability to catch bugs**, not correctness against the requirement.
- Property and fault suites only cover what the project configured. Zero executed is BLOCKED, never
  PASS.
- Lint is an extra: it catches new lint errors, not missing tests.
- The evidence proves the **staged tree** met the configured controls — not that the change is what the
  ticket asked for.
- A mutation run takes minutes. That is the price of running it before every code commit; keep
  `changedCommand` scoped to `{changedFiles}`.
