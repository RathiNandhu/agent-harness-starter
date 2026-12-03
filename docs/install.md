# Installing the pre-commit harness

The kit runs from its **own folder** and judges whatever project you run it in. Nothing is copied into
the project except `qa.config.yaml` and a small `.githooks/pre-commit` file.

## What each machine needs

- Git (on Windows: Git for Windows, which includes Git Bash)
- Python 3.9 or later
- The project's own test tools, already installed in the project (for example `npm ci`)

## 1. Put the kit on PATH

Clone this repository anywhere, then add its folder to PATH.

- **Windows (cmd or PowerShell):** add the folder to the user PATH, open a new terminal, and run
  `harness where`. `harness.cmd` runs the launcher under Git Bash.
- **macOS / Linux / Git Bash:** `export PATH="$PATH:/path/to/this/folder"` in your shell profile.

Without PATH, call it by its path: `/path/to/kit/harness check`.

## 2. Set the project up

In the project's root:

```bash
harness init
```

This creates:

- `qa.config.yaml` — copied from `examples/qa.config.example.yaml`. Fill in one command per control.
- `.githooks/pre-commit` — the hook. It runs the harness from `tools/harness/` if the kit is vendored
  in the project, otherwise from `HARNESS_HOME`, otherwise through `harness` on PATH.

Commit both files so the whole team gets them.

## 3. Turn the hook on

Once per clone:

```bash
git config core.hooksPath .githooks
```

`harness where` shows whether the hook is on and whether the config has every required command.

## 4. What the commands must do

Each command runs through bash from the root of a **snapshot of the staged tree**, with `HARNESS_HOME`
(the kit folder) and `HARNESS_PROJECT_ROOT` (the snapshot) set.

| Control | The command must write | To |
|---|---|---|
| Mutation | mutation-testing-report-schema JSON | `harness.mutation.report` |
| Property-based | JUnit XML | `harness.property.report` |
| Fault injection | JUnit XML | `harness.faultInjection.report` |
| Lint (optional) | nothing — exit 0 pass, 1 new errors, other = could not run | — |

The snapshot holds only what is in git. For everything else:

- `harness.snapshot.link` — folders the tools need that are not in git (default `node_modules`). They
  are linked into the snapshot, not copied.
- `harness.mutation.supportFiles`, `harness.snapshot.copy` — untracked files to copy in (a local tool
  config, a `.env` the fault tests read). Never commit secrets; keep them in such untracked files or in
  the environment.

## 5. The optional lint control

```bash
python3 "$HARNESS_HOME/tools/harness/lint_ratchet.py" --update -- .   # records today's errors
git add qa-lint-baseline.json                                          # the baseline is tracked
```

Then set `harness.lint.enabled: true`. The control fails only when a (file, rule) pair has more errors
than the baseline. `--update` refuses to raise a count.

## 6. CI

Copy `.github/workflows/harness.yml` into the project, add the steps that install the project's
dependencies, and make the `harness` job a required status check on the default branch. Without branch
protection the hook and the workflow are both advice.

## Checking the kit itself

```bash
harness selftest
```

Runs the kit's three fault-injection suites. Each case builds a throwaway repository, makes a real
failure (a surviving mutant, a counterexample, a stale report, a docs-only commit), and asserts the
exact exit code and the evidence written.

## Skipping

- `HARNESS_SKIP=1 git commit ...` — recorded as a forced skip; never a pass.
- `git commit --no-verify` — skips the hook and writes no evidence. CI is the backstop.
