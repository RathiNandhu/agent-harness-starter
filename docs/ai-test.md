# `harness ai-test` — Claude tests one ticket in a real browser

```
harness ai-test <TICKET-ID> [--ticket-file <path>] [--base <ref>] [--plan-only] [--headed]
```

One command, run by hand, once per ticket:

1. reads the ticket and the code change
2. Claude writes a plan: the scenarios to test, and what it cannot test through the screen
3. Playwright carries out each scenario in a real browser, one step at a time, as Claude directs
4. the harness gives each scenario a verdict **from the checks Playwright ran**
5. each passing scenario is saved as a normal Playwright test and **run again with no AI**; only a
   test that passes that replay is kept
6. a report, screenshots and logs go to `qa-evidence/ai-test/<TICKET>/<time>/`

It is separate from `harness check`. The commit gate is unchanged and calls no AI.

## Who decides what

| | Decides | Does not decide |
|---|---|---|
| Claude | what to test, which steps to take | the verdict |
| Playwright | whether each step and each check worked | what to test |
| The harness (script) | PASS / FAIL / BLOCKED | — |

A scenario is **PASS** only when all four hold: Claude reported a pass; at least one `expect_*` check
was run by Playwright and held; the last check it ran held; and the saved test passes when replayed by
script. Short of that it is **BLOCKED**, never PASS.

**FAIL** means Claude reached the feature and it behaved differently from the ticket. The report says
whether a failing check backs that up or it is Claude's reading of the screen only. A person confirms
it is a real defect.

Exit codes: `0` every scenario passed (or `--plan-only`) · `1` a scenario failed · `2` something could
not be judged.

## The saved tests

Passing scenarios are written to `harness.aiTest.specDir` (default `<playwrightDir>/tests/ai/`) as
`<ticket>-<scenario>.ai.spec.ts`, **uncommitted**. Read them before committing: an AI chose the steps
and the checks, and a check can pass for the wrong reason. Once committed they are ordinary tests: they
run by script, with no AI, wherever the rest of the suite runs.

Only steps that worked are written. Steps that did not work were Claude finding its way; the replay is
what proves the remaining steps stand on their own.

## Set up

1. In the folder where Playwright is installed: `npm install --save-dev @anthropic-ai/sdk`
2. Credentials, one of:
   - `harness.aiTest.apiKeyCommand`: a command that prints the key from a secret store, for example
     AWS Secrets Manager or SSM Parameter Store. The key goes to the agent's environment only and is
     written nowhere.
   - `ant auth login` (browser sign-in), or `ANTHROPIC_API_KEY` set in your shell.

   **Never put a key in `qa.config.yaml` or any other file in the project.**
3. In `qa.config.yaml`:

```yaml
harness.aiTest.baseUrl: http://localhost:3000
harness.aiTest.playwrightDir: e2e
harness.aiTest.storageState: e2e/.auth/user.json
harness.aiTest.ticketCommand: ./scripts/print-ticket.sh {ticket}
harness.aiTest.replayCommand: npx playwright test {spec} --project=chromium
harness.aiTest.startCommand: npm run dev
```

Every key is described in [qa.config.schema.json](../qa.config.schema.json).

**Signing in.** Give the browser a saved session (`storageState`) made by the project's own login
setup. Claude is never given a password. If the app keeps its sign-in in sessionStorage, also set
`sessionStorageFile` (Playwright's storageState does not carry sessionStorage). `prepareCommand` can
refresh the saved session before each run, and `testImport` makes saved tests use the project's own
fixtures, so they sign in the same way the rest of the suite does.

**The ticket.** This kit knows nothing about any tracker. `ticketCommand` is the project's own command
that prints the ticket and its acceptance criteria; or pass `--ticket-file`.

## What leaves the machine

The ticket text, the code change, and an outline of every page the browser visits are sent to the
model provider. Therefore:

- The command refuses to run unless the application's host is in `harness.aiTest.allowedHosts`
  (default: `localhost,127.0.0.1`). Add a host only for an environment that holds **synthetic data**.
- Never point it at production, or at any environment holding real personal or health data.
- Get the approval your organisation requires for sending source code to a model provider before the
  first run.

## Cost and limits

- Every run costs model usage. `maxScenarios` (default 6) and `maxSteps` (default 30 model turns per
  scenario) cap it; the report prints the tokens used.
- **It is not repeatable.** An AI driving a browser can reach a different answer on two runs of the
  same code. That is why the result is advisory and the saved, replayed tests are the durable output.
- A saved test proves the steps replay. It does not prove the check is the right one. Review it.
- Scenarios Claude left out are listed under "Not covered" in the report. They still need testing.
- A page outline longer than about 9,000 characters is cut before the model sees it, and a code change
  longer than 60,000 characters is cut too. The model is told when that happens.
- The browser may not navigate outside the application's own site.

## Self-test

`harness selftest` runs `tools/harness/test_ai_test.py`: 30 cases that hand the real judging code a
record of what an AI "did" and assert the verdict, with no model call and no browser. The agent-loop
cases need `node`.

## Pull requests: record on the developer's machine, check in the pipeline

```
harness pr-record <TICKET-ID> --base origin/dev [--ticket-file ticket.txt]
```

Run on the ticket's branch with everything committed. It refuses if any product source or test file
has uncommitted changes, then runs `harness check --base`, and only if that passes, `harness ai-test`.
It writes `qa-results/<TICKET>.json` and `.md`: the commit the tests ran on, both verdicts, scenario
titles and saved-test paths. No screenshots, page text, logs or ticket text go into it. Commit the
record together with the saved tests, then raise the pull request.

```
harness pr-verify --ticket <TICKET-ID> --head <commit> --base origin/<destination>
```

The pipeline's check: no build, no model, no secrets. It reads the record from the commit under test
and refuses it when it is missing, not PASS (SKIPPED for a change with no code), for a commit that is
no longer on the branch, or when the branch's own commits since then changed anything other than the
record and the saved tests. Commits that came from the destination branch are not counted, so a
pipeline that tests a merge of the destination into the pull request still works.

**The record is self-reported.** Binding it to a commit catches a stale record, not a forged one. What
a pipeline can check for itself is the replay of the saved tests and a second, independent model run.
Rebasing or squashing the branch after recording makes the record stale: run `pr-record` again.
