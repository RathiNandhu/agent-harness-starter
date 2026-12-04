#!/usr/bin/env python3
"""harness ai-test <TICKET-ID> — Claude Code and Playwright's own test agents test one ticket.

    1. the acceptance criteria come from the ticket
    2. Claude Code runs Playwright's Planner agent: scenarios for each criterion, saved as plan.md
    3. Claude Code runs Playwright's Generator agent: one Playwright test per scenario, tagged [ACn]
    4. Claude Code runs the tests with Playwright
    5. THIS FILE reads Playwright's own result file and gives the verdict per criterion
    6. a report, with each test's screenshot, goes to qa-evidence/ai-test/<TICKET>/<time>/

WRITE ONCE, THEN RERUN. Steps 2 and 3 happen only when the ticket has no tests yet (or with
--regenerate). New tests are run once so the report shows their result, and then the command stops
with "review the new tests and git add them": a person reads what the AI wrote before it counts. From
then on, every run only reruns the tests that are in the index.

WHO DECIDES WHAT. Claude Code chooses the scenarios, writes the tests and starts the run. The verdict
comes from Playwright's result file, never from what Claude Code says about it:
  - a criterion PASSES when it has at least one test and all its tests passed;
  - it FAILS when any of its tests failed;
  - it is BLOCKED when it has no test, or a test was skipped, or a test carries no known [ACn] tag.
Overall: FAIL if any criterion failed, else BLOCKED if any was blocked, else PASS.

CLAUDE CODE, NOT AN API KEY. The `claude` command runs with the developer's own Claude Code sign-in.
ANTHROPIC_API_KEY and ANTHROPIC_AUTH_TOKEN are removed from its environment, and the run is refused
unless `claude auth status` reports a claude.ai sign-in, so nothing is billed to an API account.

WHAT CLAUDE CODE MAY DO. Read the project (minus the files in harness.aiTest.denyRead), drive the
browser through Playwright's own tool server, write only inside this ticket's test folder, and run
exactly one command: the Playwright run of that folder. It cannot change the application.

WHAT LEAVES THE MACHINE. The ticket text and whatever Claude Code reads (code, page contents) go to
Anthropic under the developer's Claude Code plan. The command refuses any application host that is not
in harness.aiTest.allowedHosts (default: localhost only); use only environments with synthetic data.

    ai_test.py <TICKET-ID> [--ticket-file <path>] [--regenerate] [--hook] [--base <ref>]

EXIT CODES: 0 PASS (or SKIPPED: no code) · 1 FAIL · 2 BLOCKED, or new tests waiting for review.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "gates"))
from harness import repo_root  # noqa: E402
import changed  # noqa: E402
import config  # noqa: E402
import evidence  # noqa: E402
from run_test_depth import BASH  # noqa: E402

PASS, FAIL, BLOCKED, SKIPPED, NEW = "PASS", "FAIL", "BLOCKED", "SKIPPED", "NEW-TESTS"
TICKET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
AC_LINE = re.compile(r"^\s*[-*]\s*\**(AC\d+)\**\s*[:.)\-–]\s*(.+?)\s*$", re.M)
TAG = re.compile(r"^\s*\[(AC\d+)\]")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
STRIP_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK",
             "CLAUDE_CODE_USE_VERTEX", "GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_PREFIX")

RULES = """RULES
1. Expected outcomes come ONLY from the acceptance criteria, never from what the page currently shows.
   The application may contain a bug.
2. If the page behaves differently from a criterion, keep the assertion the criterion requires, so the
   test fails, and say so in your answer. Never weaken an assertion. Never use test.skip, test.fixme or
   soft assertions.
3. At most {per_ac} tests per acceptance criterion, and only for behaviour the criterion states. Put any
   other observation in your answer, not in a test.
4. Every scenario and test title starts with its criterion's tag: [AC1], [AC2], ... numbered in the order
   the criteria appear in the ticket.
5. Use only invented test data. Never type a real person's name, contact details or health information.
   Do not create, change or delete records unless a criterion requires it.
6. Stay inside the application at {base_url}."""

PLAN_PROMPT = """Use the playwright-test-planner subagent to create a test plan for ticket {ticket} and save it
as {plan}. Seed: {seed}.

The plan must start with a section "## Acceptance criteria" listing every criterion from the ticket,
one per line, exactly as "- AC1: <criterion text>".

Ticket {ticket}:
---
{text}
---
{files}{hints}
{rules}"""

GEN_PROMPT = """Use the playwright-test-generator subagent to write one Playwright test for every scenario in
{plan}. Put every test file in {folder}. Import test and expect the same way the seed file {seed} does,
with the import path adjusted for the test's folder. Write nothing outside {folder}.

{rules}"""

RUN_PROMPT = """Run this ticket's Playwright tests exactly once, with exactly this command and nothing else:

{cmd}

Do not change any file. Then list each test title and whether it passed or failed."""


def say(msg: str) -> None:
    print(msg, flush=True)


def stop(msg: str) -> int:
    print(f"harness ai-test: BLOCKED — {msg}\nNothing was tested. That is not a pass.", file=sys.stderr)
    return 2


def bash(cmd: str, cwd: Path, env: dict[str, str], timeout: float) -> tuple[int | None, str]:
    """A configured command through bash. (exit code or None, combined output)."""
    if not BASH:
        return None, "no usable bash found (set HARNESS_BASH to the path of Git Bash's bash.exe)"
    try:
        p = subprocess.run([BASH, "-c", cmd], cwd=cwd, env=env, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"timed out after {timeout:g} s"
    except OSError as exc:
        return None, f"could not launch bash: {exc}"
    return p.returncode, p.stdout + p.stderr


# ── inputs ───────────────────────────────────────────────────────────────────────────────────────────
def ticket_text(root: Path, cfg: dict[str, str], ticket: str, ticket_file: str | None,
                env: dict[str, str]) -> tuple[str | None, str]:
    """(text, error). The ticket comes from a file or from the project's own command; this kit knows
    nothing about any particular tracker."""
    if ticket_file:
        try:
            text = Path(ticket_file).read_text(encoding="utf-8", errors="replace").strip()
        except OSError as exc:
            return None, f"could not read --ticket-file: {exc}"
        return (text, "") if text else (None, f"--ticket-file {ticket_file} is empty")
    cmd = cfg.get("harness.aiTest.ticketCommand", "")
    if not cmd:
        return None, ("there is no ticket to test against. Pass --ticket-file <path>, or set "
                      "harness.aiTest.ticketCommand to a command that prints the ticket ({ticket} is replaced "
                      "by the ticket id).")
    rc, out = bash(cmd.replace("{ticket}", ticket), root, env, 120)
    if rc != 0:
        return None, f"harness.aiTest.ticketCommand failed (exit {rc}): {out.strip()[-300:]}"
    return (out.strip(), "") if out.strip() else (None, "harness.aiTest.ticketCommand printed nothing")


def changed_code(root: Path, base: str | None, staged: bool) -> list[str]:
    """Product source and test files in this change: staged (the commit hook), committed since the
    merge-base with `base`, or the uncommitted changes against HEAD."""
    if staged:
        names = changed.git(root, "diff", "--cached", "--name-only", "--diff-filter=ACMR")
    elif base:
        mb = changed.git(root, "merge-base", base, "HEAD")
        if mb.returncode != 0:
            return []
        names = changed.git(root, "diff", "--name-only", "--diff-filter=ACMR", mb.stdout.strip(), "HEAD")
    else:
        names = changed.git(root, "diff", "--name-only", "--diff-filter=ACMR", "HEAD")
    source, tests = changed.classify([n for n in names.stdout.splitlines() if n.strip()])
    return source + tests


def reachable(url: str) -> bool:
    """Any HTTP answer counts as up, including an error page."""
    try:
        urllib.request.urlopen(url, timeout=5).close()
        return True
    except urllib.error.HTTPError:
        return True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def kill_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    else:
        import signal
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def start_app(cmd: str, root: Path, url: str, wait_s: float, log: Path, env: dict[str, str]):
    """Start the project's own application server and wait for it. (process or None, error)."""
    if not BASH:
        return None, "no usable bash found to run harness.aiTest.startCommand"
    out = log.open("w", encoding="utf-8")
    kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    try:
        proc = subprocess.Popen([BASH, "-c", cmd], cwd=root, env=env, stdout=out, stderr=subprocess.STDOUT, **kw)
    except OSError as exc:
        return None, f"could not launch harness.aiTest.startCommand: {exc}"
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if reachable(url):
            return proc, ""
        if proc.poll() is not None:
            return None, f"harness.aiTest.startCommand exited ({proc.returncode}) before {url} answered — see {log.name}"
        time.sleep(1)
    kill_tree(proc)
    return None, f"{url} did not answer within {wait_s:g} s of harness.aiTest.startCommand — see {log.name}"


# ── Claude Code ──────────────────────────────────────────────────────────────────────────────────────
def claude_argv(cfg: dict[str, str]) -> list[str] | None:
    override = os.environ.get("HARNESS_CLAUDE") or cfg.get("harness.aiTest.claudeCommand", "")
    if override:
        return shlex.split(override)
    found = shutil.which("claude")
    return [found] if found else None


def claude_env(base_env: dict[str, str], extra: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in base_env.items() if k not in STRIP_ENV}
    env.update(extra)
    return env


def signed_in_with_plan(argv: list[str], env: dict[str, str]) -> tuple[bool, str]:
    """True only for a claude.ai sign-in (a Claude plan seat). Nothing else from the status is logged."""
    try:
        p = subprocess.run([*argv, "auth", "status"], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env=env, timeout=60, stdin=subprocess.DEVNULL)
        method = json.loads(p.stdout or "{}").get("authMethod", "")
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return False, f"could not read `claude auth status`: {exc}"
    if method != "claude.ai":
        return False, (f"Claude Code is not signed in with a Claude plan (auth method: {method or 'none'}). "
                       "Run `claude` and /login, so the test uses your seat and nothing is billed to an API account.")
    return True, ""


def run_claude(argv: list[str], prompt: str, cwd: Path, env: dict[str, str], tools: str, deny: list[str],
               model: str, timeout: float, log: Path) -> tuple[bool, str]:
    """One non-interactive Claude Code run. (completed?, its answer or the reason it did not)."""
    settings = {"permissions": {"deny": [f"Read({p})" for p in deny] + [f"Edit({p})" for p in deny]}}
    cmd = [*argv, "-p", prompt, "--setting-sources", "project", "--strict-mcp-config", "--mcp-config", ".mcp.json",
           "--allowedTools", tools, "--permission-mode", "dontAsk", "--settings", json.dumps(settings),
           "--output-format", "json", "--no-session-persistence"] + (["--model", model] if model else [])
    try:
        p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        log.write_text(f"timed out after {timeout:g} s\n", encoding="utf-8")
        return False, f"Claude Code ran past {timeout / 60:g} min and was stopped"
    except OSError as exc:
        return False, f"could not start Claude Code: {exc}"
    log.write_text(f"$ claude -p <prompt> --allowedTools {tools}\n\nPROMPT:\n{prompt}\n\nSTDOUT:\n{p.stdout}\n\n"
                   f"STDERR:\n{p.stderr}\n[exit {p.returncode}]\n", encoding="utf-8")
    try:
        out = json.loads(p.stdout)
    except ValueError:
        return False, f"Claude Code did not return a result (exit {p.returncode}) — see {log.name}"
    if out.get("is_error") or p.returncode != 0:
        return False, f"Claude Code stopped with an error: {str(out.get('result', ''))[:300]} — see {log.name}"
    return True, str(out.get("result", ""))


# ── the verdict ──────────────────────────────────────────────────────────────────────────────────────
def criteria(plan: Path) -> list[tuple[str, str]]:
    if not plan.is_file():
        return []
    seen: dict[str, str] = {}
    for ac, text in AC_LINE.findall(plan.read_text(encoding="utf-8", errors="replace")):
        seen.setdefault(ac.upper(), text)
    return list(seen.items())


def read_results(path: Path) -> list[dict]:
    """Every test in a Playwright JSON report: title, file, status, first screenshot."""
    data = json.loads(path.read_text(encoding="utf-8"))
    out: list[dict] = []

    def walk(suite: dict) -> None:
        for spec in suite.get("specs", []):
            for t in spec.get("tests", []):
                results = t.get("results") or []
                last = results[-1] if results else {}
                status = last.get("status", "skipped") if t.get("status") != "skipped" else "skipped"
                shot = next((a.get("path") for r in results for a in (r.get("attachments") or [])
                             if a.get("contentType") == "image/png" and a.get("path")), "")
                out.append({"title": spec.get("title", ""), "file": spec.get("file", ""), "status": status,
                            "error": ANSI.sub("", (last.get("error") or {}).get("message") or "").strip().split("\n")[0][:300],
                            "screenshot": shot})
        for child in suite.get("suites", []):
            walk(child)

    for s in data.get("suites", []):
        walk(s)
    return out


def judge(acs: list[tuple[str, str]], tests: list[dict], spec_files: list[str]) -> tuple[str, list[dict], list[str]]:
    """(overall, per-criterion rows, problems)."""
    problems: list[str] = []
    if not acs:
        problems.append("no acceptance criteria were found in the plan (lines like '- AC1: ...')")
    if not tests:
        problems.append("Playwright reported no tests")
    ran = {Path(t["file"]).name for t in tests}
    missing = [f for f in spec_files if Path(f).name not in ran]
    if missing:
        problems.append("these test files did not run: " + ", ".join(missing))
    known = {a for a, _ in acs}
    rows = []
    for t in tests:
        m = TAG.match(t["title"])
        if not m or m.group(1).upper() not in known:
            problems.append(f"the test \"{t['title'][:80]}\" has no tag of a known criterion")
    for ac, text in acs:
        mine = [t for t in tests if (TAG.match(t["title"]) or [None, ""])[1].upper() == ac]
        statuses = [t["status"] for t in mine]
        if not mine:
            verdict, why = BLOCKED, "no test covers it"
        elif any(s in ("failed", "timedOut", "interrupted") for s in statuses):
            verdict, why = FAIL, next(t["error"] for t in mine if t["status"] in ("failed", "timedOut", "interrupted"))
        elif any(s != "passed" for s in statuses):
            verdict, why = BLOCKED, "a test was skipped"
        else:
            verdict, why = PASS, ""
        rows.append({"ac": ac, "text": text, "verdict": verdict, "detail": why, "tests": mine})
    verdicts = [r["verdict"] for r in rows]
    overall = FAIL if FAIL in verdicts else BLOCKED if (problems or BLOCKED in verdicts or not rows) else PASS
    return overall, rows, problems


# ── report ───────────────────────────────────────────────────────────────────────────────────────────
def render(rec: dict) -> str:
    cell = lambda s: " ".join(str(s).split()).replace("|", "\\|")  # noqa: E731
    out = [f"# AI test — {rec['ticket']}", "", f"Overall: **{rec['overall']}**", "",
           f"- Application: `{rec.get('baseUrl', '')}`",
           f"- Tests: `{rec.get('testFolder', '')}` ({'written in this run, waiting for review' if rec.get('newTests') else 'reviewed and committed'})",
           f"- Generated: {rec['generatedAt']}", ""]
    if rec.get("reason"):
        out += [f"Reason: {rec['reason']}", ""]
    if rec.get("acs"):
        out += ["| Criterion | Verdict | Tests | Detail |", "|---|---|---|---|"]
        for r in rec["acs"]:
            tests = "<br>".join(f"{'✅' if t['status'] == 'passed' else '❌' if t['status'] != 'skipped' else '⏭'} "
                                f"{cell(t['title'])}" for t in r["tests"]) or "—"
            out.append(f"| **{r['ac']}**: {cell(r['text'])} | {r['verdict']} | {tests} | {cell(r['detail']) or '—'} |")
        out.append("")
    if rec.get("problems"):
        out += ["Problems:", ""] + [f"- {p}" for p in rec["problems"]] + [""]
    if rec.get("screenshots"):
        out += [f"Screenshots: `{rec['screenshots']}`", ""]
    if rec.get("claudeNotes"):
        out += ["Claude Code's notes (not part of the verdict):", "", rec["claudeNotes"].strip()[:3000], ""]
    out += ["How to read this:", "",
            "- The verdict comes from Playwright's own result file, per acceptance criterion: PASS when every",
            "  test of it passed, FAIL when one failed, BLOCKED when it has no test or a test was skipped.",
            "- NEW-TESTS: Claude Code wrote the tests in this run. Read them, `git add` the folder, run again.", ""]
    return "\n".join(out)


# ── main ─────────────────────────────────────────────────────────────────────────────────────────────
def main(argv: list[str]) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(prog="harness ai-test",
                                 description="Claude Code and Playwright's test agents test one ticket.")
    ap.add_argument("ticket", nargs="?", default="")
    ap.add_argument("--ticket-file", help="a file with the ticket text and acceptance criteria")
    ap.add_argument("--regenerate", action="store_true", help="write the ticket's tests again from scratch")
    ap.add_argument("--hook", action="store_true", help="called by the commit hook: ticket from the branch name")
    ap.add_argument("--base", help="CI/manual: judge what this branch committed since its merge-base with <ref>")
    ap.add_argument("--skip-without-code", action="store_true", help="SKIPPED (exit 0) when the change has no code")
    args = ap.parse_args(argv)

    root = repo_root()
    cfg_path = root / config.CONFIG_NAME
    if not cfg_path.is_file():
        return stop(f"{cfg_path.as_posix()} does not exist. Run `harness init`, then set the harness.aiTest.* keys.")
    cfg = config.load(cfg_path)
    get = lambda key: cfg.get(f"harness.aiTest.{key}", "")  # noqa: E731

    if args.hook and os.environ.get("HARNESS_HOOK_INDEX"):
        # The commit's own index (a temporary one for `git commit -a`): this process's git calls read it,
        # so "what is in this commit" is answered for the commit being made. Tools started from here
        # get clean_env(), which drops it again.
        os.environ["GIT_INDEX_FILE"] = os.environ["HARNESS_HOOK_INDEX"]
    ticket = args.ticket
    if args.hook and not ticket:
        pattern = get("ticketPattern")
        branch = changed.git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        m = re.search(pattern, branch) if pattern else None
        if not m:
            return stop(f"no ticket id in the branch name '{branch}' (harness.aiTest.ticketPattern: {pattern or 'not set'}). "
                        "Name the branch after the ticket, or commit with HARNESS_AI_SKIP=1 to record a skip.")
        ticket = m.group(0)
    if not ticket or not TICKET_RE.match(ticket):
        return stop(f"'{ticket}' is not a usable ticket id.")

    base_url = get("baseUrl")
    if not base_url:
        return stop("harness.aiTest.baseUrl is not set: the address of the application to test.")
    host = (urllib.parse.urlsplit(base_url).hostname or "").lower()
    allowed = [h.strip().lower() for h in get("allowedHosts").split(",") if h.strip()]
    if host not in allowed:
        return stop(f"{host or base_url} is not in harness.aiTest.allowedHosts ({', '.join(allowed)}). Page contents "
                    "go to the model provider, so only hosts you have listed are tested — and only ever an "
                    "environment that holds synthetic data.")
    pw_dir = (root / get("playwrightDir")).resolve()
    if not pw_dir.is_dir():
        return stop(f"harness.aiTest.playwrightDir ({get('playwrightDir')}) is not a folder in this project.")
    for need in (".mcp.json", ".claude/agents/playwright-test-planner.md", ".claude/agents/playwright-test-generator.md"):
        if not (pw_dir / need).is_file():
            return stop(f"Playwright's test agents are not set up in {get('playwrightDir')} ({need} is missing). "
                        "Run there: npx playwright init-agents --loop=claude")
    seed = get("seed")
    if not (pw_dir / seed).is_file():
        return stop(f"the seed test {seed} does not exist in {get('playwrightDir')} (harness.aiTest.seed).")
    try:
        timeout_s, start_wait, per_ac = float(get("timeoutMinutes")) * 60, float(get("startTimeoutSeconds")), int(get("testsPerAc"))
    except ValueError as exc:
        return stop(f"a harness.aiTest number is not a number: {exc}")

    folder = (root / get("specDir")).resolve() / ticket.lower() if get("specDir") else pw_dir / "tests" / "ai" / ticket.lower()
    rel_root = lambda p: Path(p).resolve().relative_to(root.resolve()).as_posix()  # noqa: E731
    rel_pw = folder.relative_to(pw_dir).as_posix()
    plan = folder / "plan.md"

    env = changed.clean_env({"HARNESS_PROJECT_ROOT": root.as_posix(), "QA_PROJECT_ROOT": root.as_posix()})
    files = changed_code(root, args.base, staged=args.hook)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = evidence.folder(root) / "ai-test" / ticket / stamp
    rec = {"schemaVersion": "2.0", "kind": "ai-test", "ticket": ticket, "baseUrl": base_url,
           "testFolder": rel_root(folder), "changedFiles": files, "newTests": False,
           "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "overall": BLOCKED, "reason": "", "acs": [], "problems": [], "claudeNotes": "", "seconds": {}}

    def finish(code: int) -> int:
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "result.json").write_text(json.dumps(rec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        text = render(rec)
        (run_dir / "report.md").write_text(text, encoding="utf-8")
        (run_dir.parent.parent / "latest.md").write_text(text, encoding="utf-8")
        say("\n" + text)
        say(f"harness ai-test: {rec['overall']} — evidence: {rel_root(run_dir)}/report.md")
        return code

    def block(reason: str) -> int:
        rec["overall"], rec["reason"] = BLOCKED, reason
        print(f"harness ai-test: BLOCKED — {reason}", file=sys.stderr)
        return finish(2)

    if args.skip_without_code and not files:
        rec["overall"], rec["reason"] = SKIPPED, "the change has no product source or test files, so there was nothing to test"
        return finish(0)

    if args.hook:
        unstaged = changed.git(root, "diff", "--name-only").stdout.splitlines()
        src, tst = changed.classify(unstaged)
        if src + tst:
            return block("these code files have changes that are not staged, and the app is built from the working "
                         "folder, so it would test code that is not in this commit: " + ", ".join((src + tst)[:6])
                         + ". Stage them or stash them.")

    claude = claude_argv(cfg)
    if not claude:
        return block("the `claude` command (Claude Code) was not found. Install Claude Code and sign in with /login.")
    extra_env = dict(kv.split("=", 1) for kv in get("env").split(",") if "=" in kv)
    cenv = claude_env(env, extra_env)
    ok, why = signed_in_with_plan(claude, cenv)
    if not ok:
        return block(why)

    spec_files = sorted(p for p in folder.glob("**/*.spec.ts")) if folder.is_dir() else []
    regenerate = args.regenerate or not spec_files
    if not regenerate:
        tracked = set(changed.git(root, "ls-files", "--", rel_root(folder)).stdout.splitlines())
        on_disk = {rel_root(p) for p in [*spec_files, plan] if p.is_file()}
        unreviewed = sorted(on_disk - tracked)
        modified = changed.git(root, "diff", "--name-only", "--", rel_root(folder)).stdout.split()
        if unreviewed or modified:
            return block("the ticket's tests have not been reviewed and added: "
                         + ", ".join((unreviewed + modified)[:6])
                         + f". Read them, then `git add {rel_root(folder)}` and run again.")

    ticket_body = ""
    if regenerate:
        ticket_body, err = ticket_text(root, cfg, ticket, args.ticket_file, env)
        if ticket_body is None:
            return block(err)

    run_dir.mkdir(parents=True, exist_ok=True)
    app = None
    if not reachable(base_url):
        start = get("startCommand")
        if not start:
            return block(f"{base_url} is not answering. Start the application, or set harness.aiTest.startCommand.")
        say(f"harness ai-test: starting the application ({start})")
        app, err = start_app(start, root, base_url, start_wait, run_dir / "app.log", env)
        if app is None:
            return block(err)
    try:
        prep = get("prepareCommand")
        if prep:
            say(f"harness ai-test: preparing ({prep})")
            r, out = bash(prep, pw_dir, cenv, timeout_s)
            (run_dir / "prepare.log").write_text(f"$ {prep}\n\n{out}\n[exit {r}]\n", encoding="utf-8")
            if r != 0:
                return block(f"harness.aiTest.prepareCommand failed (exit {r}) — see {rel_root(run_dir)}/prepare.log")

        deny = [p.strip() for p in get("denyRead").split(",") if p.strip()]
        model = get("model")
        rules = RULES.format(per_ac=per_ac, base_url=base_url)
        notes: list[str] = []
        if regenerate:
            if folder.is_dir():
                for old in folder.glob("**/*.spec.ts"):
                    old.unlink()
            folder.mkdir(parents=True, exist_ok=True)
            hint = ("Files this change touches (use them to also check nearby behaviour the change could break):\n"
                    + "\n".join(files[:40]) + "\n") if files else ""
            hints = f"About this application: {get('hints')}\n" if get("hints") else ""
            t0 = time.time()
            say("harness ai-test: Claude Code — Playwright planner (scenarios from the acceptance criteria)")
            ok, answer = run_claude(claude, PLAN_PROMPT.format(ticket=ticket, plan=rel_pw + "/plan.md", seed=seed,
                                                               text=ticket_body, files=hint, hints=hints, rules=rules),
                                    pw_dir, cenv, "Agent,Task,Read,Glob,Grep,LS,mcp__playwright-test__*", deny, model,
                                    timeout_s, run_dir / "claude-plan.log")
            rec["seconds"]["plan"] = round(time.time() - t0)
            if not ok:
                return block(f"planning: {answer}")
            if not criteria(plan):
                return block(f"the planner wrote no acceptance criteria to {rel_root(plan)} — see claude-plan.log")
            notes.append(answer)
            t0 = time.time()
            say("harness ai-test: Claude Code — Playwright generator (one test per scenario)")
            ok, answer = run_claude(claude, GEN_PROMPT.format(plan=rel_pw + "/plan.md", folder=rel_pw, seed=seed,
                                                              rules=rules),
                                    pw_dir, cenv, f"Agent,Task,Read,Glob,Grep,LS,Write({rel_pw}/**),Edit({rel_pw}/**),"
                                    "mcp__playwright-test__*", deny, model, timeout_s, run_dir / "claude-generate.log")
            rec["seconds"]["generate"] = round(time.time() - t0)
            if not ok:
                return block(f"writing the tests: {answer}")
            notes.append(answer)
            spec_files = sorted(folder.glob("**/*.spec.ts"))
            if not spec_files:
                return block(f"the generator wrote no test files to {rel_root(folder)} — see claude-generate.log")
            rec["newTests"] = True

        results = run_dir / "playwright-results.json"
        run_cmd = f"npx playwright test {rel_pw} {get('runArgs')}".strip() + " --reporter=list,json"
        cenv_run = dict(cenv, PLAYWRIGHT_JSON_OUTPUT_NAME=str(results))
        if results.exists():
            results.unlink()
        t0 = time.time()
        say(f"harness ai-test: Claude Code — run the tests ({run_cmd})")
        ok, answer = run_claude(claude, RUN_PROMPT.format(cmd=run_cmd), pw_dir, cenv_run, f"Bash({run_cmd})", deny,
                                model, timeout_s, run_dir / "claude-run.log")
        rec["seconds"]["run"] = round(time.time() - t0)
        notes.append(answer)
        rec["claudeNotes"] = "\n\n".join(n for n in notes if n)
        if not results.is_file():
            return block("Playwright wrote no result file, so the run cannot be judged"
                         + ("" if ok else f" ({answer})") + " — see claude-run.log")
        try:
            tests = read_results(results)
        except (OSError, ValueError) as exc:
            return block(f"Playwright's result file could not be read: {exc}")

        overall, rows, problems = judge(criteria(plan), tests,
                                        [p.relative_to(pw_dir).as_posix() for p in spec_files])
        shots = run_dir / "screenshots"
        for i, t in enumerate(tests, 1):
            src = Path(t["screenshot"]) if t["screenshot"] else None
            if src and src.is_file():
                shots.mkdir(exist_ok=True)
                name = f"{i:02d}-" + re.sub(r"[^A-Za-z0-9]+", "-", t["title"])[:60].strip("-") + ".png"
                shutil.copyfile(src, shots / name)
                t["screenshot"] = f"screenshots/{name}"
        rec.update(acs=rows, problems=problems, overall=overall,
                   screenshots=rel_root(shots) if shots.is_dir() else "",
                   specFiles=[rel_root(p) for p in spec_files])
        if rec["newTests"]:
            rec["reason"] = (f"Claude Code wrote new tests (result above: {overall}). Read them, then "
                             f"`git add {rel_root(folder)}` and run again — only reviewed tests count.")
            rec["overall"] = NEW
            return finish(2)
        return finish({PASS: 0, FAIL: 1}.get(overall, 2))
    finally:
        if app is not None:
            kill_tree(app)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
