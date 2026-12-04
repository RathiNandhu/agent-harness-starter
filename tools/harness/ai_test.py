#!/usr/bin/env python3
"""harness ai-test <TICKET-ID> — Claude tests one ticket through a real browser, and this file judges it.

    1. read the ticket and the code change
    2. Claude writes a plan (scenarios)                       ai_agent.mjs
    3. Playwright carries out each scenario, step by step      ai_agent.mjs
    4. THIS FILE gives each scenario a verdict from the checks Playwright ran
    5. each passing scenario is written as a normal Playwright test and RUN AGAIN WITH NO AI;
       only a test that passes that replay is kept
    6. a report and the evidence go to qa-evidence/ai-test/<TICKET>/<time>/

WHO DECIDES WHAT. Claude chooses what to test and how to click through it. It does not give the
verdict. A scenario is PASS only when (a) Claude reported a pass, (b) at least one `expect_*` check was
run by Playwright and held, (c) the last check it ran held, and (d) the saved test passes when run
again by script. Anything short of that is BLOCKED, never PASS. FAIL means Claude reached the feature
and it behaved differently from the ticket; the report says whether a failing check backs that up.

THIS IS NOT THE COMMIT GATE. `harness check` is unchanged and calls no AI. This command is run once
per ticket, by hand, and its result is advisory: an AI driving a browser can reach a different answer
on two runs of the same code. The durable output is the saved test files, which a person reviews and
commits; from then on they run by script like any other test.

WHAT LEAVES THE MACHINE. The ticket text, the code change, and an outline of each page the browser
visits are sent to the model provider. So the command refuses to run against any host that is not in
`harness.aiTest.allowedHosts` (default: localhost only), and it must only ever be pointed at an
environment that holds synthetic data.

    ai_test.py <TICKET-ID> [--ticket-file <path>] [--base <ref>] [--plan-only] [--headed]

EXIT CODES: 0 every scenario passed (or --plan-only) · 1 at least one scenario FAILED ·
2 nothing could be judged, or some scenario could not be (BLOCKED). 2 is not a pass.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import threading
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

PASS, FAIL, BLOCKED = "PASS", "FAIL", "BLOCKED"
DIFF_LIMIT = 60_000  # characters of diff sent to the model; a longer one is cut and SAID to be cut
TICKET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
CHECK_TOOLS = ("expect_visible", "expect_hidden", "expect_text", "expect_value", "expect_url")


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


def code_change(root: Path, base: str | None) -> tuple[list[str], str, bool, str]:
    """(changed code files, diff text, truncated?, what it was compared with).

    No base: the uncommitted changes (working tree against HEAD). With --base: only what is COMMITTED
    on this branch since the merge-base. Uncommitted edits are left out then, so unrelated local work
    is never sent to the model as part of the ticket's change."""
    refs, label = ["HEAD"], "HEAD (uncommitted changes)"
    if base:
        mb = changed.git(root, "merge-base", base, "HEAD")
        if mb.returncode != 0:
            return [], "", False, f"{base} (not found: the plan uses the ticket alone)"
        refs, label = [mb.stdout.strip(), "HEAD"], f"{base} (commits since merge-base {mb.stdout.strip()[:12]})"
    names = changed.git(root, "diff", "--name-only", "--diff-filter=ACMR", *refs)
    if names.returncode != 0:
        return [], "", False, f"{label} (git diff failed: the plan uses the ticket alone)"
    source, tests = changed.classify([n for n in names.stdout.splitlines() if n.strip()])
    files = source + tests
    if not files:
        return [], "", False, label
    diff = changed.git(root, "diff", *refs, "--", *files).stdout
    return files, diff[:DIFF_LIMIT], len(diff) > DIFF_LIMIT, label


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
    """Start the project's own dev server and wait for it. (process or None, error)."""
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


# ── the saved test ───────────────────────────────────────────────────────────────────────────────────
def js(value) -> str:
    """A string as a TypeScript literal."""
    return json.dumps(str(value), ensure_ascii=False)


def locator(t: dict) -> str:
    by, value, exact = t.get("by"), t.get("value", ""), t.get("exact")
    opt = "" if exact is None else f", {{ exact: {str(bool(exact)).lower()} }}"
    if by == "role":
        parts = []
        if t.get("name") is not None:
            parts.append(f"name: {js(t['name'])}")
            if exact is not None:
                parts.append(f"exact: {str(bool(exact)).lower()}")
        expr = f"page.getByRole({js(value)}" + (f", {{ {', '.join(parts)} }}" if parts else "") + ")"
    elif by == "label":
        expr = f"page.getByLabel({js(value)}{opt})"
    elif by == "placeholder":
        expr = f"page.getByPlaceholder({js(value)}{opt})"
    elif by == "text":
        expr = f"page.getByText({js(value)}{opt})"
    elif by == "testid":
        expr = f"page.getByTestId({js(value)})"
    else:
        expr = f"page.locator({js(value)})"
    nth = t.get("nth")
    return f"{expr}.nth({nth})" if isinstance(nth, int) and not isinstance(nth, bool) else expr


def goto(url: str, base_url: str, relative: bool) -> str:
    """Same-site addresses are written as paths, so the saved test follows the project's own baseURL
    to whichever environment it is run against."""
    u, b = urllib.parse.urlsplit(url), urllib.parse.urlsplit(base_url)
    if relative and (u.scheme, u.netloc) == (b.scheme, b.netloc):
        url = urllib.parse.urlunsplit(("", "", u.path or "/", u.query, u.fragment))
    return f"await page.goto({js(url)});"


def statement(a: dict, base_url: str, relative: bool) -> str:
    tool, i = a["tool"], a.get("input", {})
    loc = locator(i["target"]) if isinstance(i.get("target"), dict) else ""
    if tool == "navigate":
        return goto(i["url"], base_url, relative)
    if tool == "click":
        return f"await {loc}.click();"
    if tool == "fill":
        return f"await {loc}.fill({js(i['value'])});"
    if tool == "press":
        return f"await {loc}.press({js(i['key'])});" if loc else f"await page.keyboard.press({js(i['key'])});"
    if tool == "select_option":
        return f"await {loc}.selectOption({js(i['value'])});"
    if tool == "set_checked":
        return f"await {loc}.setChecked({str(bool(i['checked'])).lower()});"
    if tool == "hover":
        return f"await {loc}.hover();"
    if tool == "expect_visible":
        return f"await expect({loc}).toBeVisible();"
    if tool == "expect_hidden":
        return f"await expect({loc}).toBeHidden();"
    if tool == "expect_text":
        return f"await expect({loc}).toContainText({js(i['text'])});"
    if tool == "expect_value":
        return f"await expect({loc}).toHaveValue({js(i['value'])});"
    if tool == "expect_url":
        pattern = re.sub(r"[.*+?^${}()|\[\]\\/]", lambda m: "\\" + m.group(0), str(i["contains"]))
        return f"await expect(page).toHaveURL(new RegExp({js(pattern)}));"
    raise ValueError(f"no code for action {tool}")


DEFAULT_IMPORT = "import { test, expect } from '@playwright/test';"


def spec_source(ticket: str, scn: dict, base_url: str, start_path: str, relative: bool, model: str,
                test_import: str = DEFAULT_IMPORT) -> str:
    """The scenario as a Playwright test: the steps that worked, in order. Steps that did not work
    were the AI finding its way and are left out; the replay proves the rest still stands alone."""
    start = urllib.parse.urljoin(base_url, start_path or "/")
    body = [goto(start, base_url, relative)]
    body += [statement(a, base_url, relative) for a in scn["actions"] if a.get("ok")]
    one_line = lambda s: " ".join(str(s).split())  # noqa: E731
    lines = [
        f"// Generated by `harness ai-test {ticket}` ({model}). REVIEW BEFORE COMMITTING: an AI chose these",
        "// steps and checks. Confirm they test what the ticket asks, and tighten any check that would",
        "// still pass if the feature were broken.",
        f"// Expected: {one_line(scn.get('expected', ''))}",
        test_import or DEFAULT_IMPORT,
        "",
        f"test({js(ticket + ' ' + scn['id'] + ': ' + one_line(scn['title']))}, async ({{ page }}) => {{",
        *[f"  {s}" for s in body],
        "});",
        "",
    ]
    return "\n".join(lines)


# ── the verdict ──────────────────────────────────────────────────────────────────────────────────────
def describe(a: dict) -> str:
    i = a.get("input", {})
    t = i.get("target") or {}
    what = " ".join(str(x) for x in (t.get("by"), t.get("value"), t.get("name")) if x)
    extra = i.get("text") or i.get("value") or i.get("contains") or ""
    return f"{a['tool']} {what} {js(extra) if extra else ''}".strip()


def judge(scn: dict) -> tuple[str, str]:
    """(verdict before replay, detail). PASS here still has to survive the replay."""
    if scn.get("blocked"):
        return BLOCKED, scn["blocked"]
    fin = scn.get("finish")
    if not fin:
        return BLOCKED, "the AI gave no verdict"
    checks = [a for a in scn.get("actions", []) if a.get("tool") in CHECK_TOOLS]
    held = [a for a in checks if a.get("ok")]
    broke = [a for a in checks if not a.get("ok")]
    reason = " ".join(str(fin.get("reason", "")).split())
    if fin.get("verdict") == "blocked":
        return BLOCKED, reason or "the AI could not judge this scenario"
    if fin.get("verdict") == "fail":
        if broke:
            last = broke[-1]
            return FAIL, f"{reason} — failing check: {describe(last)} ({last.get('error')})"
        return FAIL, f"{reason} — NO failing check was recorded, so this is the AI's reading of the screen only"
    if fin.get("verdict") != "pass":
        return BLOCKED, f"unknown verdict {fin.get('verdict')!r}"
    if not held:
        return BLOCKED, "the AI reported a pass but no check was run, so nothing was measured"
    if not checks[-1].get("ok"):
        return BLOCKED, f"the AI reported a pass but its last check did not hold: {describe(checks[-1])}"
    return PASS, reason


def worst(verdicts: list[str]) -> str:
    if not verdicts:
        return BLOCKED
    return FAIL if FAIL in verdicts else BLOCKED if BLOCKED in verdicts else PASS


# ── report ───────────────────────────────────────────────────────────────────────────────────────────
def render(rec: dict) -> str:
    cell = lambda s: " ".join(str(s).split()).replace("|", "\\|")  # noqa: E731
    out = [f"# AI test — {rec['ticket']}", "",
           f"Overall: **{rec['overall']}**", "",
           f"- Application: `{rec['baseUrl']}`",
           f"- Model: `{rec['model']}`",
           f"- Code change compared with: {rec['comparedWith']}",
           f"- Generated: {rec['generatedAt']}", ""]
    if rec.get("reason"):
        out += [f"Reason: {rec['reason']}", ""]
    if rec["scenarios"]:
        out += ["| Scenario | Verdict | Checks held / broke | Detail | Saved test | Screenshot |",
                "|---|---|---|---|---|---|"]
        for s in rec["scenarios"]:
            out.append(f"| {cell(s['id'] + ': ' + s['title'])} | {s['verdict']} | {s['checksHeld']} / {s['checksBroke']} "
                       f"| {cell(s['detail'])} | {('`' + s['spec'] + '`') if s.get('spec') else '—'} "
                       f"| {s.get('screenshot') or '—'} |")
        out.append("")
    elif rec.get("plan"):
        out += ["Planned scenarios (not run):", ""]
        out += [f"- **{cell(p['id'] + ': ' + p['title'])}** — {cell(p.get('expected', ''))}" for p in rec["plan"]]
        out.append("")
    if rec.get("planDropped"):
        out += [f"The plan had {rec['planDropped']} more scenario(s) than harness.aiTest.maxScenarios allows; "
                "they were not run.", ""]
    if rec.get("notCovered"):
        out += ["Not covered by this run (needs testing another way):", ""]
        out += [f"- {cell(n)}" for n in rec["notCovered"]] + [""]
    u = rec.get("usage") or {}
    if u.get("requests"):
        out += [f"Model usage: {u['requests']} request(s), {u.get('input', 0) + u.get('cacheRead', 0) + u.get('cacheWrite', 0)} "
                f"input tokens ({u.get('cacheRead', 0)} read from cache), {u.get('output', 0)} output tokens.", ""]
    out += ["How to read this:", "",
            "- PASS: the AI reported a pass, a check run by Playwright held, and the saved test passed when "
            "run again with no AI. Review the saved test before committing it.",
            "- FAIL: the AI reached the feature and it behaved differently from the ticket. A person confirms "
            "it is a real defect.",
            "- BLOCKED: nothing was proven for that scenario. It is not a pass.",
            "- This result is advisory. `harness check` is the commit gate and uses no AI.", ""]
    return "\n".join(out)


# ── main ─────────────────────────────────────────────────────────────────────────────────────────────
def run_agent(job_path: Path, run_dir: Path, env: dict[str, str], timeout_s: float) -> tuple[int | None, str]:
    """Run the agent, echoing its progress and keeping it in agent.log. (exit code or None, note)."""
    override = os.environ.get("HARNESS_AI_AGENT", "")  # the self-test's stand-in for the real agent
    if override:
        if not BASH:
            return None, "no usable bash found"
        argv = [BASH, "-c", f'{override} "{job_path.as_posix()}"']
    else:
        node = shutil.which("node")
        if not node:
            return None, "node is not installed, so the browser agent cannot run"
        argv = [node, str(HERE / "ai_agent.mjs"), str(job_path)]
    try:
        proc = subprocess.Popen(argv, cwd=run_dir, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace")
    except OSError as exc:
        return None, f"could not launch the agent: {exc}"
    timed_out = threading.Event()

    def expire() -> None:
        timed_out.set()
        kill_tree(proc)

    timer = threading.Timer(timeout_s, expire)
    timer.start()
    try:
        with (run_dir / "agent.log").open("w", encoding="utf-8") as log:
            for line in proc.stdout:  # type: ignore[union-attr]
                log.write(line)
                say(f"  {line.rstrip()}")
        proc.wait()
    finally:
        timer.cancel()
    if timed_out.is_set():
        return None, f"the agent ran past harness.aiTest.timeoutMinutes ({timeout_s / 60:g} min) and was stopped"
    return proc.returncode, ""


def main(argv: list[str]) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(prog="harness ai-test", description="Claude tests one ticket through a real browser.")
    ap.add_argument("ticket")
    ap.add_argument("--ticket-file", help="a file holding the ticket text and acceptance criteria")
    ap.add_argument("--base", help="send only what this branch has COMMITTED since its merge-base with this ref "
                         "(default: the uncommitted changes against HEAD)")
    ap.add_argument("--plan-only", action="store_true", help="write the plan and stop; no browser, nothing tested")
    ap.add_argument("--skip-without-code", action="store_true",
                    help="CI: when the change has no product source or test files, record SKIPPED and exit 0 "
                         "without calling the model")
    ap.add_argument("--headed", action="store_true", help="show the browser window")
    args = ap.parse_args(argv)
    if not TICKET_RE.match(args.ticket):
        return stop(f"'{args.ticket}' is not a usable ticket id (letters, digits, '-', '_' and '.' only).")

    root = repo_root()
    cfg_path = root / config.CONFIG_NAME
    if not cfg_path.is_file():
        return stop(f"{cfg_path.as_posix()} does not exist. Run `harness init`, then set the harness.aiTest.* keys.")
    cfg = config.load(cfg_path)
    get = lambda key: cfg.get(f"harness.aiTest.{key}", "")  # noqa: E731

    base_url = get("baseUrl")
    if not base_url:
        return stop("harness.aiTest.baseUrl is not set: the address of the application to test.")
    host = urllib.parse.urlsplit(base_url).hostname or ""
    allowed = [h.strip().lower() for h in get("allowedHosts").split(",") if h.strip()]
    if host.lower() not in allowed:
        return stop(f"{host or base_url} is not in harness.aiTest.allowedHosts ({', '.join(allowed)}). Page contents "
                    "are sent to the model provider, so this only runs against hosts you have listed — and only "
                    "ever an environment that holds synthetic data.")

    try:
        max_scenarios, max_steps = int(get("maxScenarios")), int(get("maxSteps"))
        timeout_s, start_wait = float(get("timeoutMinutes")) * 60, float(get("startTimeoutSeconds"))
        action_ms = int(get("actionTimeoutMs"))
    except ValueError as exc:
        return stop(f"a harness.aiTest number is not a number: {exc}")

    pw_dir = (root / get("playwrightDir")).resolve()
    if not pw_dir.is_dir():
        return stop(f"harness.aiTest.playwrightDir ({get('playwrightDir')}) is not a folder in this project.")
    storage = get("storageState")
    if storage and not (root / storage).is_file() and not get("prepareCommand"):
        return stop(f"harness.aiTest.storageState ({storage}) does not exist. Create the signed-in session first.")
    seed_file = get("sessionStorageFile")
    test_import = get("testImport") or DEFAULT_IMPORT
    if "\n" in test_import or not test_import.startswith("import "):
        return stop("harness.aiTest.testImport must be one import line, for example "
                    "import { test, expect } from '../../src/fixtures/test';")
    spec_dir = (root / get("specDir")).resolve() if get("specDir") else pw_dir / "tests" / "ai"
    relative = get("relativeUrls").lower() != "false"

    env = changed.clean_env({"HARNESS_PROJECT_ROOT": root.as_posix(), "QA_PROJECT_ROOT": root.as_posix()})
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = evidence.folder(root) / "ai-test" / args.ticket / stamp
    rel = lambda p: Path(p).resolve().relative_to(root.resolve()).as_posix()  # noqa: E731

    # Checked before the ticket is fetched: a change with no code needs neither the tracker nor the model.
    files, diff, truncated, compared = code_change(root, args.base)
    if args.skip_without_code and not files:
        run_dir.mkdir(parents=True, exist_ok=True)
        rec = {"schemaVersion": "1.0", "kind": "ai-test", "ticket": args.ticket, "comparedWith": compared,
               "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"), "overall": "SKIPPED",
               "reason": "the change has no product source or test files, so there was nothing for the AI to test"}
        (run_dir / "result.json").write_text(json.dumps(rec, indent=2) + "\n", encoding="utf-8")
        text_out = (f"# AI test — {args.ticket}\n\nOverall: **SKIPPED**\n\n- Code change compared with: {compared}\n\n"
                    f"Reason: {rec['reason']}. SKIPPED is not a pass: nothing was measured.\n")
        (run_dir / "report.md").write_text(text_out, encoding="utf-8")
        (run_dir.parent.parent / "latest.md").write_text(text_out, encoding="utf-8")
        say(text_out)
        say(f"harness ai-test: SKIPPED — evidence: {rel(run_dir)}/report.md")
        return 0

    text, err = ticket_text(root, cfg, args.ticket, args.ticket_file, env)
    if text is None:
        return stop(err)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "ticket.txt").write_text(text + "\n", encoding="utf-8")

    rec = {"schemaVersion": "1.0", "kind": "ai-test", "ticket": args.ticket, "baseUrl": base_url,
           "model": get("model"), "comparedWith": compared, "changedFiles": files,
           "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "overall": BLOCKED, "reason": "", "plan": [], "planDropped": 0, "notCovered": [], "scenarios": [],
           "usage": {}}

    def finish(code: int) -> int:
        (run_dir / "result.json").write_text(json.dumps(rec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        report = render(rec)
        (run_dir / "report.md").write_text(report, encoding="utf-8")
        (run_dir.parent.parent / "latest.md").write_text(report, encoding="utf-8")
        say("\n" + report)
        say(f"harness ai-test: {rec['overall']} — evidence: {rel(run_dir)}/report.md")
        return code

    def block(reason: str) -> int:
        rec["overall"], rec["reason"] = BLOCKED, reason
        print(f"harness ai-test: BLOCKED — {reason}", file=sys.stderr)
        return finish(2)

    # The API key, when the project fetches it from a secret store. It goes to the agent's environment
    # only: never into job.json, a log, or the evidence folder.
    agent_env = dict(env)
    key_cmd = get("apiKeyCommand")
    if key_cmd and not os.environ.get("HARNESS_AI_MODEL_SCRIPT"):
        rc, out = bash(key_cmd, root, env, 60)
        if rc != 0 or not out.strip():
            return block(f"harness.aiTest.apiKeyCommand did not return a key (exit {rc}). Its output is not shown.")
        agent_env["ANTHROPIC_API_KEY"] = out.strip().splitlines()[-1].strip()

    app = None
    if not args.plan_only and not reachable(base_url):
        start = get("startCommand")
        if not start:
            return block(f"{base_url} is not answering. Start the application, or set harness.aiTest.startCommand "
                         "so this command can start it.")
        say(f"harness ai-test: starting the application ({start})")
        app, err = start_app(start, root, base_url, start_wait, run_dir / "app.log", env)
        if app is None:
            return block(err)

    try:
        prep = get("prepareCommand")
        if prep and not args.plan_only:
            # The project's own step before the AI starts, typically refreshing a saved sign-in.
            say(f"harness ai-test: preparing ({prep})")
            r, out = bash(prep, pw_dir, env, timeout_s)
            (run_dir / "prepare.log").write_text(f"$ {prep}\n\n{out}\n[exit {r}]\n", encoding="utf-8")
            if r != 0:
                return block(f"harness.aiTest.prepareCommand failed (exit {r}) — see {rel(run_dir)}/prepare.log")
        for name, path in (("storageState", storage), ("sessionStorageFile", seed_file)):
            if path and not args.plan_only and not (root / path).is_file():
                return block(f"harness.aiTest.{name} ({path}) does not exist. Create the signed-in session first.")
        if seed_file and not args.plan_only:
            try:
                seed = json.loads((root / seed_file).read_text(encoding="utf-8"))
                if not isinstance(seed, dict) or not all(isinstance(v, str) for v in seed.values()):
                    raise ValueError("it must be a JSON object of string values")
            except ValueError as exc:
                return block(f"harness.aiTest.sessionStorageFile ({seed_file}) is not usable: {exc}")

        job = {"ticket": args.ticket, "ticketText": text, "changedFiles": files, "diffText": diff,
               "diffTruncated": truncated, "baseUrl": base_url, "startPath": get("startPath") or "/",
               "hints": get("hints"), "model": get("model"), "effort": get("effort"),
               "fallbacks": get("fallbacks"), "maxScenarios": max_scenarios, "maxSteps": max_steps,
               "actionTimeoutMs": action_ms, "headless": not args.headed, "planOnly": args.plan_only,
               "storageState": (root / storage).as_posix() if storage else "",
               "sessionStorageFile": (root / seed_file).as_posix() if seed_file else "",
               "moduleDirs": [pw_dir.as_posix(), root.as_posix()], "outDir": run_dir.as_posix()}
        job_path = run_dir / "job.json"
        job_path.write_text(json.dumps(job, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if truncated:
            say(f"harness ai-test: the code change is longer than {DIFF_LIMIT} characters; the model was given the "
                "first part and told it is cut.")
        say(f"harness ai-test: {args.ticket} against {base_url} with {get('model')}")
        rc, note = run_agent(job_path, run_dir, agent_env, timeout_s)
        result_path = run_dir / "agent-result.json"
        if rc is None:
            return block(note)
        try:
            result = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return block(f"the agent left no readable result (exit {rc}) — see {rel(run_dir)}/agent.log")
        plan = result.get("plan") or {}
        rec.update(plan=plan.get("scenarios", []), planDropped=plan.get("dropped", 0),
                   notCovered=plan.get("notCovered", []), usage=result.get("usage", {}))
        if result.get("status") != "ok":
            return block(result.get("reason") or "the agent could not run")
        if args.plan_only:
            rec["overall"], rec["reason"] = "PLAN-ONLY", "Only the plan was written. Nothing was tested."
            return finish(0)

        replay_cmd = get("replayCommand") or "npx playwright test {spec}"
        for scn in result.get("scenarios", []):
            verdict, detail = judge(scn)
            checks = [a for a in scn.get("actions", []) if a.get("tool") in CHECK_TOOLS]
            row = {"id": scn["id"], "title": scn.get("title", ""), "verdict": verdict, "detail": detail,
                   "checksHeld": sum(1 for a in checks if a.get("ok")),
                   "checksBroke": sum(1 for a in checks if not a.get("ok")), "spec": "",
                   "screenshot": f"{rel(run_dir)}/{scn['screenshot']}" if scn.get("screenshot") else ""}
            if verdict == PASS:
                # The step that turns "the AI saw it work" into something a script can repeat.
                safe = re.sub(r"[^a-z0-9]+", "-", f"{args.ticket}-{scn['id']}".lower()).strip("-")
                spec = spec_dir / f"{safe}.ai.spec.ts"
                spec.parent.mkdir(parents=True, exist_ok=True)
                spec.write_text(spec_source(args.ticket, scn, base_url, job["startPath"], relative, get("model"),
                                            test_import),
                                encoding="utf-8", newline="\n")
                try:
                    target = spec.relative_to(pw_dir).as_posix()
                except ValueError:
                    target = spec.as_posix()
                say(f"harness ai-test: replaying {scn['id']} with no AI")
                r, out = bash(replay_cmd.replace("{spec}", target), pw_dir, env, timeout_s)
                (run_dir / f"replay-{safe}.log").write_text(
                    f"$ {replay_cmd.replace('{spec}', target)}\n\n{out}\n[exit {r}]\n", encoding="utf-8")
                if r == 0:
                    row["spec"] = rel(spec) if root.resolve() in spec.resolve().parents else spec.as_posix()
                else:
                    rejected = run_dir / "specs-rejected"
                    rejected.mkdir(exist_ok=True)
                    shutil.move(str(spec), str(rejected / spec.name))
                    row["verdict"] = BLOCKED
                    row["detail"] = (f"the AI saw this pass, but the saved test did not pass when run again with no AI "
                                     f"(exit {r}), so nothing repeatable was proven — see {rel(run_dir)}/replay-{safe}.log")
            rec["scenarios"].append(row)

        if not rec["scenarios"]:
            return block("the plan had no scenarios, so nothing was tested")
        rec["overall"] = worst([s["verdict"] for s in rec["scenarios"]])
        return finish({PASS: 0, FAIL: 1}.get(rec["overall"], 2))
    finally:
        if app is not None:
            kill_tree(app)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
