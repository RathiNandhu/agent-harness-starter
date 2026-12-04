#!/usr/bin/env python3
"""Fault injection for `harness ai-test` (ai_test.py) and its place in the commit hook.

The claims under test:
  - the verdict per acceptance criterion comes from Playwright's own result file, never from what
    Claude Code says;
  - new tests are written once and never count until a person has added them to git;
  - Claude Code runs with a Claude plan sign-in, no API key in its environment, may write only into
    the ticket's test folder, may run only the one Playwright command, and may not read secrets;
  - the commit hook runs the AI test only after every script control passed.

`claude` is replaced by a stand-in (HARNESS_CLAUDE) that writes a plan, test files and a Playwright
JSON result as each case prepares them, and notes how it was called. No model, no browser.

Run: python3 tools/harness/test_ai_test.py
Exit 0 = every case behaved as specified. Exit 1 = ai-test does not do what it claims.
"""

from __future__ import annotations

import http.server
import json
import os
import socket
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import testkit as tk  # noqa: E402
import ai_test  # noqa: E402

results = tk.Results()
EV = "qa-evidence/ai-test"
FOLDER = "e2e/tests/ai/t-1"

FAKE_CLAUDE = tk.FAKE_CLAUDE


class Quiet(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.end_headers()

    def log_message(self, *_a):
        pass


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Quiet)
threading.Thread(target=server.serve_forever, daemon=True).start()
UP = f"http://127.0.0.1:{server.server_address[1]}"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def sandbox(agents: bool = True, **over: str) -> Path:
    def cfg(root: Path) -> dict[str, str]:
        base = {"harness.aiTest.baseUrl": UP, "harness.aiTest.playwrightDir": "e2e",
                "harness.aiTest.ticketPattern": "T-[0-9]+"}
        base.update(over)
        return tk.full(root, **base)
    root = tk.sandbox(cfg)
    tk.put(root, "tools/fake_claude.py", FAKE_CLAUDE)
    tk.put(root, "e2e/tests/seed.spec.ts", "// seed\n")
    tk.put(root, "ticket.txt", "AC1: saves. AC2: refuses an empty name.\n")
    if agents:
        tk.put(root, "e2e/.mcp.json", "{}\n")
        tk.put(root, "e2e/.claude/agents/playwright-test-planner.md", "planner\n")
        tk.put(root, "e2e/.claude/agents/playwright-test-generator.md", "generator\n")
    tk.git(root, "add", "-A", check=True)
    tk.git(root, "commit", "-q", "-m", "setup", check=True)
    return root


def run(root: Path, *args: str, **env: str) -> tuple[int, str]:
    (root / "marks").mkdir(exist_ok=True)
    extra = {"HARNESS_CLAUDE": f'{tk.PY} "{(root / "tools/fake_claude.py").as_posix()}"',
             "FAKE_MARKS": (root / "marks/claude.jsonl").as_posix(), "ANTHROPIC_API_KEY": "sk-should-be-removed"}
    extra.update(env)
    return tk.run_script(root, "ai_test.py", *args, **extra)


def first(root: Path, **env: str) -> tuple[int, str]:
    return run(root, "T-1", "--ticket-file", "ticket.txt", **env)


def accept(root: Path) -> None:
    tk.git(root, "add", FOLDER, check=True)
    tk.git(root, "commit", "-q", "-m", "reviewed tests", check=True)


def calls(root: Path) -> list[dict]:
    p = root / "marks/claude.jsonl"
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.is_file() else []


def report(root: Path) -> str:
    p = root / EV / "latest.md"
    return p.read_text(encoding="utf-8") if p.is_file() else ""


def case(name: str, body, expect_rc: int, **sandbox_over) -> None:
    root = None
    try:
        root = sandbox(**sandbox_over)
        rc, out, wrong = body(root)
        ok = rc == expect_rc and wrong is None
        results.add(name, ok, f"exit {rc}" + ("" if ok else f" (wanted {expect_rc}); {wrong or out.strip()[-400:]}"))
    finally:
        if root is not None:
            tk.cleanup(root)


def results_env(*rows) -> dict[str, str]:
    return {"FAKE_RESULTS": json.dumps([list(r) for r in rows])}


OK1 = ("[AC1] saves", "ai/t-1/ac1.spec.ts", "passed")
OK2 = ("[AC2] refuses empty", "ai/t-1/ac2.spec.ts", "passed")


# ── write once, review, then rerun ───────────────────────────────────────────────────────────────────
def first_run(root):
    rc, out = first(root)
    c = calls(root)
    wrong = None
    if [x["phase"] for x in c] != ["plan", "generate", "run"]:
        wrong = f"phases {[x['phase'] for x in c]}"
    elif not (root / FOLDER / "ac1.spec.ts").is_file() or "Overall: **NEW-TESTS**" not in report(root):
        wrong = "no tests written, or not reported as waiting for review"
    elif f"git add {FOLDER}" not in report(root):
        wrong = "the report does not say how to accept the tests"
    return rc, out, wrong


case("first run: Claude Code plans, writes and runs the tests; they wait for review (NEW-TESTS, exit 2)", first_run, 2)


def rerun_pass(root):
    first(root)
    accept(root)
    (root / "marks/claude.jsonl").unlink()
    rc, out = run(root, "T-1")
    c = calls(root)
    return rc, out, None if [x["phase"] for x in c] == ["run"] and "Overall: **PASS**" in report(root) else \
        f"phases {[x['phase'] for x in c]}, or not PASS"


case("reviewed tests: only rerun, no new tests written, every criterion passes: PASS", rerun_pass, 0)


def rerun_fail(root):
    first(root)
    accept(root)
    rc, out = run(root, "T-1", **results_env(OK1, ("[AC2] refuses empty", "ai/t-1/ac2.spec.ts", "failed")))
    return rc, out, None if "| **AC2**" in report(root) and "| FAIL |" in report(root) else "AC2 not reported as FAIL"


case("a test fails: its criterion FAILS and so does the run", rerun_fail, 1)


def claude_says_pass(root):
    first(root)
    accept(root)
    rc, out = run(root, "T-1", FAKE_ANSWER="All tests passed.",
                  **results_env(OK1, ("[AC2] refuses empty", "ai/t-1/ac2.spec.ts", "failed")))
    return rc, out, None if "Overall: **FAIL**" in report(root) else "Claude Code's own summary decided the verdict"


case("Claude Code says 'all passed' but Playwright's file says a test failed: FAIL", claude_says_pass, 1)


def blocked_case(rows, needle):
    def body(root):
        first(root)
        accept(root)
        rc, out = run(root, "T-1", **results_env(*rows))
        return rc, out, None if needle in report(root) and "Overall: **BLOCKED**" in report(root) else f"wanted '{needle}'"
    return body


case("a criterion with no test: BLOCKED", blocked_case([OK1, ("[AC1] also saves", "ai/t-1/ac2.spec.ts", "passed")],
                                                        "no test covers it"), 2)
case("a skipped test: BLOCKED", blocked_case([OK1, ("[AC2] refuses empty", "ai/t-1/ac2.spec.ts", "skipped")],
                                              "a test was skipped"), 2)
case("a test without a known [ACn] tag: BLOCKED",
     blocked_case([OK1, OK2, ("checks something else", "ai/t-1/ac2.spec.ts", "passed")], "has no tag"), 2)
case("a test file that did not run: BLOCKED", blocked_case([OK1], "did not run"), 2)


def no_results(root):
    first(root)
    accept(root)
    rc, out = run(root, "T-1", FAKE_NO_RESULTS="1")
    return rc, out, None if "no result file" in report(root) else "ran without a result file"


case("Playwright wrote no result file: BLOCKED", no_results, 2)


def unreviewed(root):
    first(root)
    (root / "marks/claude.jsonl").unlink()
    rc, out = run(root, "T-1")
    return rc, out, None if not calls(root) and "have not been reviewed" in out else "unreviewed tests were run"


case("tests written but not added to git: BLOCKED, and Claude Code is not even started", unreviewed, 2)


def edited_after_review(root):
    first(root)
    accept(root)
    tk.put(root, f"{FOLDER}/ac1.spec.ts", "// changed after review\n")
    rc, out = run(root, "T-1")
    return rc, out, None if "have not been reviewed" in out else "an edited test counted without review"


case("a reviewed test edited afterwards and not re-added: BLOCKED", edited_after_review, 2)


def regenerate(root):
    first(root)
    accept(root)
    (root / "marks/claude.jsonl").unlink()
    rc, out = run(root, "T-1", "--regenerate", "--ticket-file", "ticket.txt")
    return rc, out, None if [x["phase"] for x in calls(root)] == ["plan", "generate", "run"] else "did not regenerate"


case("--regenerate writes the tests again (and they wait for review again)", regenerate, 2)


# ── Claude Code: plan seat, limits ───────────────────────────────────────────────────────────────────
def limits(root):
    rc, out = first(root)
    c = calls(root)
    gen = next(x for x in c if x["phase"] == "generate")
    run_ = next(x for x in c if x["phase"] == "run")
    deny = json.loads(gen["settings"])["permissions"]["deny"]
    wrong = None
    if any(x["apiKey"] for x in c):
        wrong = "ANTHROPIC_API_KEY reached Claude Code"
    elif "Write(tests/ai/t-1/**)" not in gen["tools"] or "Write(**" in gen["tools"] or gen["tools"].count("Write(") != 1:
        wrong = f"writes not limited to the ticket folder: {gen['tools']}"
    elif run_["tools"] != "Bash(npx playwright test tests/ai/t-1 --reporter=list,json)":
        wrong = f"the run may do more than the one command: {run_['tools']}"
    elif not any(".env" in d for d in deny) or not any(".auth" in d for d in deny):
        wrong = f"secrets are not denied: {deny}"
    elif not all(Path(x["cwd"]).name == "e2e" for x in c):
        wrong = "Claude Code did not run in the Playwright folder"
    return rc, out, wrong


case("Claude Code gets no API key, writes only the ticket's folder, runs only the one command, cannot read secrets",
     limits, 2)


def api_signin(root):
    rc, out = first(root, FAKE_AUTH="apiKey")
    return rc, out, None if not [x for x in calls(root) if x["phase"] != "other"] and "not signed in with a Claude plan" in out \
        else "ran without a Claude plan sign-in"


case("Claude Code signed in with an API key instead of a Claude plan: refused, nothing runs", api_signin, 2)


def no_agents(root):
    rc, out = first(root)
    return rc, out, None if "init-agents" in out and not calls(root) else "ran without Playwright's agents set up"


case("Playwright's test agents not set up: refused, with the command to set them up", no_agents, 2, agents=False)


def bad_host(root):
    rc, out = first(root)
    return rc, out, None if "allowedHosts" in out and not calls(root) else "tested a host that is not allowed"


case("an application host that is not allowed: refused before anything runs", bad_host, 2,
     **{"harness.aiTest.baseUrl": "https://qa.example.com"})


def app_down(root):
    rc, out = first(root)
    return rc, out, None if "not answering" in out and not [x for x in calls(root) if x["phase"] != "other"] else "ran with the app down"


case("the application is not answering and there is no startCommand: BLOCKED", app_down, 2,
     **{"harness.aiTest.baseUrl": f"http://127.0.0.1:{free_port()}"})


def planner_no_acs(root):
    rc, out = first(root, FAKE_PLAN="# a plan without a criteria list\n")
    return rc, out, None if "no acceptance criteria" in report(root) else "a plan without criteria was used"


case("the planner wrote no acceptance-criteria list: BLOCKED", planner_no_acs, 2)


# ── the commit hook ──────────────────────────────────────────────────────────────────────────────────
def hook(root: Path, **env: str) -> tuple[int, str]:
    (root / "marks").mkdir(exist_ok=True)
    extra = {"HARNESS_CLAUDE": f'{tk.PY} "{(root / "tools/fake_claude.py").as_posix()}"',
             "FAKE_MARKS": (root / "marks/claude.jsonl").as_posix()}
    extra.update(env)
    return tk.run_script(root, "precommit.py", **extra)


def ready_branch(root: Path) -> None:
    tk.git(root, "checkout", "-q", "-b", "feat/T-1-thing", check=True)
    first(root)
    accept(root)
    tk.stage(root, "src/a.ts", "export const a = 5;\n")


def hook_pass(root):
    ready_branch(root)
    rc, out = hook(root)
    rec = json.loads(next((root / "qa-evidence").glob("*.json")).read_text(encoding="utf-8"))
    names = [c["name"] for c in rec["controls"]]
    return rc, out, None if names[-1] == "ai-test" and rec["overall"] == "PASS" else f"controls {names}, overall {rec['overall']}"


case("commit hook: script controls pass, then the AI test passes: the commit may go ahead", hook_pass, 0,
     **{"harness.aiTest.onCommit": "true"})


def hook_ai_fail(root):
    ready_branch(root)
    rc, out = hook(root, **results_env(OK1, ("[AC2] refuses empty", "ai/t-1/ac2.spec.ts", "failed")))
    return rc, out, None if "ai-test" in out or rc == 1 else "the AI failure did not stop the commit"


case("commit hook: the AI test fails: the commit is blocked", hook_ai_fail, 1, **{"harness.aiTest.onCommit": "true"})


def hook_script_fails_first(root):
    ready_branch(root)
    cfg = (root / "qa.config.yaml").read_text(encoding="utf-8")
    import re
    tk.put(root, "qa.config.yaml", re.sub(r"^harness\.mutation\.changedCommand:.*$",
                                         f"harness.mutation.changedCommand: {tk.FAKE_CMD} mutation 4 6", cfg, flags=re.M))
    tk.git(root, "add", "qa.config.yaml", check=True)
    (root / "marks/claude.jsonl").unlink()
    rc, out = hook(root)
    return rc, out, None if not calls(root) else "the AI ran although a script control failed"


case("commit hook: a script control fails: the AI test is not started", hook_script_fails_first, 1,
     **{"harness.aiTest.onCommit": "true"})


def hook_no_ticket(root):
    first(root)
    accept(root)
    tk.stage(root, "src/a.ts", "export const a = 5;\n")
    rc, out = hook(root)
    return rc, out, None if "no ticket id in the branch" in out else "ran without a ticket id"


case("commit hook: no ticket id in the branch name: blocked, saying why", hook_no_ticket, 2,
     **{"harness.aiTest.onCommit": "true"})


def hook_unstaged(root):
    ready_branch(root)
    tk.put(root, "src/feature.ts", "export const notStaged = 1;\n")
    tk.git(root, "add", "-N", "src/feature.ts", check=True)
    rc, out = hook(root)
    return rc, out, None if "not staged" in out else "tested a working folder that differs from the commit"


case("commit hook: code changes that are not staged: blocked (the app would test other code)", hook_unstaged, 2,
     **{"harness.aiTest.onCommit": "true"})


def hook_off(root):
    ready_branch(root)
    (root / "marks/claude.jsonl").unlink()
    rc, out = hook(root)
    return rc, out, None if not calls(root) else "the AI ran although onCommit is off"


case("commit hook: onCommit not switched on: no AI test, script controls only", hook_off, 0)


def hook_skip(root):
    ready_branch(root)
    (root / "marks/claude.jsonl").unlink()
    rc, out = hook(root, HARNESS_AI_SKIP="1")
    rec = json.loads(next((root / "qa-evidence").glob("*.json")).read_text(encoding="utf-8"))
    row = rec["controls"][-1]
    return rc, out, None if not calls(root) and row["verdict"] == "SKIPPED" and "Not a pass" in row["detail"] else "skip not recorded"


case("commit hook: HARNESS_AI_SKIP=1 lets the commit through, recorded as SKIPPED (not a pass)", hook_skip, 0,
     **{"harness.aiTest.onCommit": "true"})


# ── the result record travels with the commit ────────────────────────────────────────────────────────
HOOKS = (tk.KIT / ".githooks").as_posix()


def real_commit(root: Path, *args: str, **env: str):
    (root / "marks").mkdir(exist_ok=True)
    extra = {"HARNESS_CLAUDE": f'{tk.PY} "{(root / "tools/fake_claude.py").as_posix()}"',
             "FAKE_MARKS": (root / "marks/claude.jsonl").as_posix()}
    extra.update(env)
    return tk.git(root, "-c", f"core.hooksPath={HOOKS}", "commit", "-q", "-m", "T-1 change", *args,
                  env=tk.env_for(root, **extra))


def tree_without_record(root: Path, rev: str = "HEAD") -> str:
    idx = root / "marks" / "tmp.index"
    env = dict(tk.env_for(root), GIT_INDEX_FILE=str(idx))
    tk.git(root, "read-tree", rev, env=env, check=True)
    tk.git(root, "rm", "-q", "--cached", "--ignore-unmatch", "qa-results/T-1.json", env=env, check=True)
    out = tk.git(root, "write-tree", env=env, check=True).stdout.strip()
    idx.unlink()
    return out


def record_in_commit(root, args=(), **env):
    ready_branch(root)
    if "-a" in args:
        tk.git(root, "reset", "-q", "--", "src/a.ts", check=True)   # unstaged: only -a brings it in
    p = real_commit(root, *args, **env)
    shown = tk.git(root, "show", "HEAD:qa-results/T-1.json")
    if p.returncode != 0 or shown.returncode != 0:
        return p.returncode, p.stdout + p.stderr, ("the commit did not go through with the record in it: "
                                                   + " | ".join((p.stdout + p.stderr).strip().splitlines()[-6:]))
    rec = json.loads(shown.stdout)
    files = tk.git(root, "show", "--name-only", "--format=", "HEAD").stdout.split()
    wrong = None
    if rec.get("testedTree") != tree_without_record(root):
        wrong = "testedTree is not the committed code"
    elif [a["ac"] for a in rec["aiTest"]["acs"]] != ["AC1", "AC2"] or rec["overall"] != "PASS":
        wrong = f"record contents: {rec}"
    elif "saves" in shown.stdout or "refuses" in shown.stdout:
        wrong = "test titles or criterion text leaked into the record"
    elif "src/a.ts" not in files:
        wrong = f"the code change is not in the commit: {files}"
    return p.returncode, p.stdout + p.stderr, wrong


case("real `git commit`: the AI test passes and the result record is added to that same commit, bound to its code",
     lambda root: record_in_commit(root), 0, **{"harness.aiTest.onCommit": "true"})
case("real `git commit -a` (temporary index): the record is in the commit too",
     lambda root: record_in_commit(root, ("-a",)), 0, **{"harness.aiTest.onCommit": "true"})


def manual_check_stages_nothing(root):
    ready_branch(root)
    rc, out = hook(root)            # precommit.py run by hand: HARNESS_IN_HOOK is not set
    staged = tk.git(root, "diff", "--cached", "--name-only").stdout.split()
    return rc, out, None if "qa-results/T-1.json" not in staged else "a manual check staged the record"


case("a manual `harness check` never stages the record", manual_check_stages_nothing, 0,
     **{"harness.aiTest.onCommit": "true"})


def no_record_on_fail(root):
    ready_branch(root)
    p = real_commit(root, **results_env(OK1, ("[AC2] refuses empty", "ai/t-1/ac2.spec.ts", "failed")))
    return p.returncode, p.stdout + p.stderr, None if not (root / "qa-results/T-1.json").exists() else "wrote a record for a failure"


case("the AI test fails: the commit is refused and no record is written", no_record_on_fail, 1,
     **{"harness.aiTest.onCommit": "true"})


# ── parsing ──────────────────────────────────────────────────────────────────────────────────────────
def parsing() -> None:
    root = Path(os.environ.get("TEMP", "/tmp")) / "ai-test-parse.md"
    root.write_text("# Plan\n## Acceptance criteria\n- AC1: saves a name\n* **AC2**: refuses empty\n- AC1: duplicate\n"
                    "Text mentioning AC3: not a list line\n", encoding="utf-8")
    acs = ai_test.criteria(root)
    root.unlink()
    ok = acs == [("AC1", "saves a name"), ("AC2", "refuses empty")]
    results.add("plan parsing: criteria lines are read once each, prose is ignored", ok, str(acs))


parsing()

server.shutdown()
sys.exit(results.finish("harness ai-test fault injection", "ai-test"))
