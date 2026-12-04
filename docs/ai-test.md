# AI ticket test — Claude Code and Playwright's own test agents

```
harness ai-test <TICKET-ID> [--ticket-file <path>] [--regenerate]
```

Or on every code commit, after the script controls pass (`harness.aiTest.onCommit: true`):

```
git commit
  1. harness check: mutation, property-based, fault injection, lint ── FAIL → blocked, no AI
  2. ticket id from the branch name (harness.aiTest.ticketPattern), app started, sign-in prepared
  3. Claude Code + Playwright's test agents:
       Planner   → scenarios from each acceptance criterion, saved as plan.md
       Generator → one Playwright test per scenario, titled [AC1] ..., [AC2] ...
       Run       → Claude Code runs the tests with Playwright
  4. the verdict per criterion, from Playwright's own result file
  5. report and screenshots in qa-evidence/ai-test/<TICKET>/<time>/
```

## Write once, review, then rerun

| Run | What happens | Exit |
|---|---|---|
| The ticket has no tests yet | Planner, Generator, Run. The result is shown, and the run stops as **NEW-TESTS**: read the tests, `git add` the folder, run again | 2 |
| Tests exist but are not added to git (or edited since) | Stops: only reviewed tests count. Claude Code is not started | 2 |
| Reviewed tests | Run only: Claude Code runs the saved tests | 0 / 1 / 2 |
| `--regenerate` | Writes the tests again from scratch; they wait for review again | 2 |

## The verdict

From Playwright's JSON result file for that run, never from what Claude Code says:

- a criterion **PASSES** when it has at least one test and all its tests passed;
- it **FAILS** when any of its tests failed;
- it is **BLOCKED** when it has no test, or a test was skipped;
- a test without a known `[ACn]` tag, a test file that did not run, or no result file → **BLOCKED**.

Overall: FAIL if any criterion failed, else BLOCKED if anything was blocked, else PASS. The criteria
list is in `plan.md` (lines `- AC1: ...`), committed with the tests, so a second model can later answer
the same questions.

## Claude Code, not an API key

The `claude` command runs with the developer's Claude Code sign-in. `ANTHROPIC_API_KEY` and
`ANTHROPIC_AUTH_TOKEN` are removed from its environment, and the run is refused unless
`claude auth status` reports a claude.ai sign-in. Nothing is billed to an API account; the run uses the
seat's normal allowance.

| What Claude Code may do | |
|---|---|
| Read | the project, except `harness.aiTest.denyRead` (default: `.env` files, `.auth/`, `.auth-local/`) |
| Browser | Playwright's own tool server (`.mcp.json` from `init-agents`) |
| Write | only the ticket's test folder |
| Run | exactly one command: `npx playwright test <ticket folder> <runArgs> --reporter=list,json` |

It cannot change the application.

## Set up (once per project)

1. In the Playwright folder: `npx playwright init-agents --loop=claude --project=<project>` (adds
   `.claude/agents/` and `.mcp.json`). Make the seed test (`harness.aiTest.seed`) open the app signed
   in, the way the project's own tests do.
2. In `qa.config.yaml`:

```yaml
harness.aiTest.baseUrl: http://localhost:3000
harness.aiTest.playwrightDir: e2e
harness.aiTest.seed: tests/seed.spec.ts
harness.aiTest.env: PLAYWRIGHT_BASE_URL=http://localhost:3000
harness.aiTest.runArgs: --project=chromium
harness.aiTest.ticketCommand: ./scripts/print-ticket.sh {ticket}
harness.aiTest.ticketPattern: PROJ-[0-9]+
harness.aiTest.startCommand: npm run preview
harness.aiTest.onCommit: true
```

Every key is in [qa.config.schema.json](../qa.config.schema.json).

## What leaves the machine

The ticket text and whatever Claude Code reads (code, page contents) go to Anthropic under the
developer's Claude Code plan. Any host not in `harness.aiTest.allowedHosts` (default
`localhost,127.0.0.1`) is refused. Point it only at environments with synthetic data, and get the
approval your organisation requires.

## Limits

- **New tests need a person.** A test can check the wrong thing; the review step is there for that.
- **Writing is not repeatable.** Two `--regenerate` runs can produce different tests. Once reviewed,
  the tests are fixed.
- **Time.** A first run (plan, write, run) took about 3 minutes on a small page; reruns take seconds
  plus the app build. A commit that triggers it waits for all of it.
- **Bypass.** `HARNESS_AI_SKIP=1 git commit` records the AI test as SKIPPED (not a pass);
  `--no-verify` skips the whole hook.

## Pull requests

`harness pr-record` / `harness pr-verify` record the result for a pull request and let the pipeline
check it belongs to that code. The record is self-reported: it catches a stale record, not a forged one.

## Self-test

`tools/harness/test_ai_test.py` (26 cases) and `tools/harness/test_pr_record.py` (13 cases) use a
stand-in for `claude`: no model, no browser.
