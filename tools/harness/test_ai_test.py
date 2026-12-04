#!/usr/bin/env python3
"""Fault injection for `harness ai-test` (ai_test.py, ai_agent.mjs).

The claim under test: **the AI never gives the verdict.** Each case hands the real ai_test.py a record
of what an AI "did" and asserts the exact exit code, what the report says, and whether a test file was
saved. No case calls a model or opens a browser:

  - most cases replace the agent with a stand-in that writes a prepared record (HARNESS_AI_AGENT);
  - the last cases run the REAL agent loop (ai_agent.mjs, needs node) against a scripted model and a
    fake browser, so the loop, the stay-inside-the-application rule and the step limit are exercised.

Run: python3 tools/harness/test_ai_test.py
Exit 0 = every case behaved as specified. Exit 1 = ai-test does not do what it claims.
Exit 3 = a case could not run here (node is not installed) — not a pass for that case.
"""

from __future__ import annotations

import http.server
import json
import shutil
import socket
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import testkit as tk  # noqa: E402
import ai_test  # noqa: E402

results = tk.Results()
EV = "qa-evidence/ai-test"
SECRET = "sk-test-SECRET-123"

FAKE_AGENT = r'''
import json, os, pathlib, sys
job = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
out = pathlib.Path(job["outDir"])
mark = os.environ.get("FAKE_AGENT_MARK")
if mark:
    key = "yes" if os.environ.get("ANTHROPIC_API_KEY") == "''' + SECRET + r'''" else "no"
    pathlib.Path(mark).write_text(f"ran key={key} planOnly={job['planOnly']}", encoding="utf-8")
result = json.loads(pathlib.Path(os.environ["FAKE_AGENT_RESULT"]).read_text(encoding="utf-8"))
(out / "agent-result.json").write_text(json.dumps(result), encoding="utf-8")
print("stand-in agent ran")
sys.exit(0 if result.get("status") == "ok" else 2)
'''

FAKE_REPLAY = r'''
import pathlib, sys
rc, spec = int(sys.argv[1]), pathlib.Path(sys.argv[2])
if not spec.is_file():
    print("spec not found:", spec); sys.exit(9)
print("replayed", spec.as_posix())
sys.exit(rc)
'''

FAKE_BROWSER = r'''
import fs from "node:fs";
export async function launch() {
  return {
    async newScenario() {},
    async act(name, input) {
      if (input?.target?.value === "missing") throw new Error("no element matches");
    },
    async observe() { return { url: "http://127.0.0.1/", title: "Sandbox", snapshot: '- button "Save"' }; },
    async screenshot(file) { fs.writeFileSync(file, "png"); },
    async close() {},
  };
}
'''


class Quiet(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *_a):
        pass


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Quiet)
threading.Thread(target=server.serve_forever, daemon=True).start()
UP = f"http://127.0.0.1:{server.server_address[1]}"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def act(tool: str, ok: bool = True, **inp) -> dict:
    return {"n": 0, "tool": tool, "input": inp, "check": tool.startswith("expect_"), "ok": ok,
            "error": None if ok else "Timeout 8000ms exceeded"}


SAVE = {"by": "role", "value": "button", "name": "Save"}
STEPS_OK = [act("click", target=SAVE), act("expect_text", target={"by": "testid", "value": "toast"}, text="Saved")]


def scn(sid: str, verdict: str | None, actions: list[dict], blocked: str | None = None) -> dict:
    return {"id": sid, "title": f"scenario {sid}", "steps": "do it", "expected": "it shows Saved",
            "actions": actions, "blocked": blocked, "screenshot": None,
            "finish": {"verdict": verdict, "reason": f"the AI said {verdict}"} if verdict else None}


def agent_result(*scns: dict, status: str = "ok", reason: str = "") -> dict:
    return {"status": status, "reason": reason, "model": "scripted",
            "plan": {"scenarios": [{k: s[k] for k in ("id", "title", "steps", "expected")} for s in scns],
                     "dropped": 0, "notCovered": ["the reminder email is sent by a background job"]},
            "scenarios": list(scns),
            "usage": {"requests": 3, "input": 100, "output": 50, "cacheRead": 0, "cacheWrite": 0}}


def sandbox(replay_rc: int = 0, **over: str) -> Path:
    def cfg(root: Path) -> dict[str, str]:
        base = {"harness.aiTest.baseUrl": UP,
                "harness.aiTest.replayCommand": f'{tk.PY} tools/fake_replay.py {replay_rc} {{spec}}'}
        base.update(over)
        return tk.full(root, **base)
    root = tk.sandbox(cfg)
    tk.put(root, "tools/fake_agent.py", FAKE_AGENT)
    tk.put(root, "tools/fake_replay.py", FAKE_REPLAY)
    tk.put(root, "ticket.txt", "As a user I can save the form.\nAC1: a 'Saved' message appears.\n")
    return root


def run(root: Path, result: dict | None, *args: str, ticket_file: bool = True, **env: str) -> tuple[int, str]:
    extra = dict(env)
    if result is not None:
        tk.put(root, "marks/result.json", json.dumps(result))
        extra.setdefault("HARNESS_AI_AGENT", f'{tk.PY} "{(root / "tools/fake_agent.py").as_posix()}"')
        extra["FAKE_AGENT_RESULT"] = (root / "marks/result.json").as_posix()
        extra["FAKE_AGENT_MARK"] = (root / "marks/agent.txt").as_posix()
    argv = ["T-1", *(["--ticket-file", "ticket.txt"] if ticket_file else []), *args]
    return tk.run_script(root, "ai_test.py", *argv, **extra)


def specs(root: Path) -> list[str]:
    return sorted(p.name for p in (root / "tests" / "ai").glob("*.spec.ts")) if (root / "tests" / "ai").is_dir() else []


def report(root: Path) -> str:
    p = root / EV / "latest.md"
    return p.read_text(encoding="utf-8") if p.is_file() else ""


def agent_ran(root: Path) -> bool:
    return (root / "marks" / "agent.txt").is_file()


def case(name: str, build, expect_rc: int, check) -> None:
    """build(root) -> (rc, out). check(root, out) -> None when right, or a string saying what is wrong."""
    root = None
    try:
        root, (rc, out) = build()
        wrong = check(root, out)
        ok = rc == expect_rc and wrong is None
        results.add(name, ok, f"exit {rc}" + ("" if ok else f" (wanted {expect_rc}); {wrong or out.strip()[-300:]}"))
    finally:
        if root is not None:
            tk.cleanup(root)


def with_result(result: dict | None, *args: str, replay_rc: int = 0, ticket_file: bool = True, cfg: dict | None = None,
                **env: str):
    def build():
        root = sandbox(replay_rc, **(cfg or {}))
        return root, run(root, result, *args, ticket_file=ticket_file, **env)
    return build


# ── the verdict belongs to the checks, not to the AI ─────────────────────────────────────────────────
def saved_and_passed(root: Path, out: str) -> str | None:
    if specs(root) != ["t-1-s1.ai.spec.ts"]:
        return f"saved tests: {specs(root)}"
    src = (root / "tests/ai/t-1-s1.ai.spec.ts").read_text(encoding="utf-8")
    for want in ('await page.goto("/");', 'page.getByRole("button", { name: "Save" }).click();',
                 'expect(page.getByTestId("toast")).toContainText("Saved");', "REVIEW BEFORE COMMITTING"):
        if want not in src:
            return f"saved test lacks: {want}"
    rep = report(root)
    if "Overall: **PASS**" not in rep or "background job" not in rep:
        return "the report does not say PASS or drops what the plan did not cover"
    return None


case("pass + a check that held + a clean replay: PASS, and the scenario is saved as a Playwright test",
     with_result(agent_result(scn("S1", "pass", STEPS_OK))), 0, saved_and_passed)

case("the AI says pass but ran no check: BLOCKED — its opinion alone measures nothing",
     with_result(agent_result(scn("S1", "pass", [act("click", target=SAVE)]))), 2,
     lambda r, o: None if not specs(r) and "no check was run" in report(r) else "saved a test or did not say why")

case("the AI says pass but its LAST check did not hold: BLOCKED",
     with_result(agent_result(scn("S1", "pass", STEPS_OK + [act("expect_visible", ok=False, target=SAVE)]))), 2,
     lambda r, o: None if not specs(r) and "last check did not hold" in report(r) else "did not block on the broken check")

case("the saved test fails when run again with no AI: BLOCKED, and the test is not kept",
     with_result(agent_result(scn("S1", "pass", STEPS_OK)), replay_rc=1), 2,
     lambda r, o: None if not specs(r) and "did not pass when run again with no AI" in report(r)
     and list((r / EV / "T-1").glob("*/specs-rejected/*.spec.ts")) else "kept an unrepeatable test, or lost the rejected copy")

case("the AI reports a failure backed by a failing check: FAIL (exit 1), nothing saved",
     with_result(agent_result(scn("S1", "fail", [act("click", target=SAVE),
                                                  act("expect_text", ok=False, target=SAVE, text="Saved")]))), 1,
     lambda r, o: None if not specs(r) and "failing check: expect_text" in report(r) else "FAIL lacks its failing check")

case("the AI reports a failure with NO failing check: still FAIL, and the report says it is unconfirmed",
     with_result(agent_result(scn("S1", "fail", [act("click", target=SAVE)]))), 1,
     lambda r, o: None if "NO failing check was recorded" in report(r) else "an unconfirmed failure is not labelled")

case("one scenario passes and one is blocked: overall BLOCKED, the passing one is still saved",
     with_result(agent_result(scn("S1", "pass", STEPS_OK), scn("S2", None, [], blocked="no verdict within 30 steps"))), 2,
     lambda r, o: None if specs(r) == ["t-1-s1.ai.spec.ts"] and "Overall: **BLOCKED**" in report(r) else "wrong overall")

case("a failure outranks a block: overall FAIL",
     with_result(agent_result(scn("S1", "blocked", []), scn("S2", "fail", [act("expect_visible", ok=False, target=SAVE)]))), 1,
     lambda r, o: None if "Overall: **FAIL**" in report(r) else "wrong overall")

case("the agent could not run (no SDK, bad key): BLOCKED with its reason",
     with_result(agent_result(status="blocked", reason="the Claude API rejected the credentials (401).")), 2,
     lambda r, o: None if "rejected the credentials" in report(r) else "the reason is lost")

case("a plan with no scenarios: BLOCKED — an empty run is not a pass",
     with_result(agent_result()), 2,
     lambda r, o: None if "nothing was tested" in report(r) else "an empty plan was not blocked")

# ── it refuses to start when it should ───────────────────────────────────────────────────────────────
case("the application is on a host that is not allowed: refused before anything is sent to a model",
     with_result(agent_result(scn("S1", "pass", STEPS_OK)), cfg={"harness.aiTest.baseUrl": "https://app.example.com"}), 2,
     lambda r, o: None if not agent_ran(r) and "allowedHosts" in o else "the agent ran against a host that was not allowed")

case("no ticket text (no --ticket-file, no ticketCommand): refused, the agent never runs",
     with_result(agent_result(scn("S1", "pass", STEPS_OK)), ticket_file=False), 2,
     lambda r, o: None if not agent_ran(r) and "no ticket" in o else "ran without a ticket")

case("the application is not answering and there is no startCommand: BLOCKED",
     with_result(agent_result(scn("S1", "pass", STEPS_OK)),
                 cfg={"harness.aiTest.baseUrl": f"http://127.0.0.1:{free_port()}"}), 2,
     lambda r, o: None if not agent_ran(r) and "not answering" in o else "ran against an application that is down")


def started_app():
    port = free_port()
    root = sandbox(**{"harness.aiTest.baseUrl": f"http://127.0.0.1:{port}",
                      "harness.aiTest.startCommand": f"{tk.PY} -m http.server {port} --bind 127.0.0.1",
                      "harness.aiTest.startTimeoutSeconds": "30"})
    rc_out = run(root, agent_result(scn("S1", "pass", STEPS_OK)))
    try:  # the command must also have stopped what it started
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            tk.put(root, "marks/still-up.txt", "x")
    except OSError:
        pass
    return root, rc_out


case("startCommand: the application is started for the run and stopped afterwards",
     started_app, 0,
     lambda r, o: None if agent_ran(r) and not (r / "marks/still-up.txt").exists() else "not started, or left running")

# ── secrets and plan-only ────────────────────────────────────────────────────────────────────────────
def key_stays_out(root: Path, out: str) -> str | None:
    if "key=yes" not in (root / "marks/agent.txt").read_text(encoding="utf-8"):
        return "the key did not reach the agent"
    leaked = [p.name for p in (root / "qa-evidence").rglob("*") if p.is_file()
              and SECRET in p.read_text(encoding="utf-8", errors="replace")]
    return f"the key was written to {leaked}" if leaked or SECRET in out else None


case("apiKeyCommand: the key reaches the agent's environment and is written nowhere",
     with_result(agent_result(scn("S1", "pass", STEPS_OK)), cfg={"harness.aiTest.apiKeyCommand": f"echo {SECRET}"}), 0,
     key_stays_out)

case("apiKeyCommand that fails: BLOCKED, and its output is not echoed",
     with_result(agent_result(scn("S1", "pass", STEPS_OK)),
                 cfg={"harness.aiTest.apiKeyCommand": f"echo {SECRET}; exit 3"}), 2,
     lambda r, o: None if not agent_ran(r) and SECRET not in o and SECRET not in report(r) else "leaked or ran")

case("--plan-only: the plan is written, nothing is tested, and the report says so",
     with_result(agent_result(), "--plan-only", cfg={"harness.aiTest.baseUrl": f"http://127.0.0.1:{free_port()}"}), 0,
     lambda r, o: None if "planOnly=True" in (r / "marks/agent.txt").read_text(encoding="utf-8")
     and "Nothing was tested" in report(r) and "PLAN-ONLY" in report(r) else "plan-only claimed more than a plan")


# ── project hooks: prepareCommand, sessionStorageFile, testImport ────────────────────────────────────
case("prepareCommand fails (for example the sign-in could not be refreshed): BLOCKED, the agent never runs",
     with_result(agent_result(scn("S1", "pass", STEPS_OK)), cfg={"harness.aiTest.prepareCommand": "exit 4"}), 2,
     lambda r, o: None if not agent_ran(r) and "prepareCommand failed (exit 4)" in report(r) else "ran after a failed prepare")

case("sessionStorageFile is missing: BLOCKED — a signed-out browser would test the login page",
     with_result(agent_result(scn("S1", "pass", STEPS_OK)), cfg={"harness.aiTest.sessionStorageFile": "auth/none.json"}), 2,
     lambda r, o: None if not agent_ran(r) and "does not exist" in report(r) else "ran without the session")

case("sessionStorageFile that is not a JSON object of strings: BLOCKED",
     lambda: (lambda root: (root, (tk.put(root, "auth/s.json", '{"a": 1}'),
                                   run(root, agent_result(scn("S1", "pass", STEPS_OK))))[1]))(
         sandbox(**{"harness.aiTest.sessionStorageFile": "auth/s.json"})), 2,
     lambda r, o: None if not agent_ran(r) and "is not usable" in report(r) else "accepted a bad session file")

case("testImport: the saved test imports the project's own fixtures",
     with_result(agent_result(scn("S1", "pass", STEPS_OK)),
                 cfg={"harness.aiTest.testImport": "import { test, expect } from '../../src/fixtures/test';"}), 0,
     lambda r, o: None if "from '../../src/fixtures/test';" in (r / "tests/ai/t-1-s1.ai.spec.ts").read_text(encoding="utf-8")
     else "the configured import was not used")

case("testImport that is not an import line: refused before anything runs",
     with_result(agent_result(scn("S1", "pass", STEPS_OK)), cfg={"harness.aiTest.testImport": "require('x')"}), 2,
     lambda r, o: None if not agent_ran(r) and "must be one import line" in o else "accepted a bad import")


def base_sends_only_commits() -> None:
    root = sandbox()
    try:
        tk.git(root, "checkout", "-q", "-b", "ticket", check=True)
        tk.stage(root, "src/feature.ts", "export const feature = 1;\n")
        tk.git(root, "commit", "-q", "-m", "ticket work", check=True)
        tk.put(root, "src/unrelated.ts", "export const local = 'not part of the ticket';\n")
        tk.git(root, "add", "-N", "src/unrelated.ts", check=True)
        tk.put(root, "src/a.ts", "export const a = 99; // uncommitted local edit\n")
        with_base = ai_test.code_change(root, "base")
        without = ai_test.code_change(root, None)
        ok = (with_base[0] == ["src/feature.ts"] and "unrelated" not in with_base[1] and "a = 99" not in with_base[1]
              and "src/a.ts" in without[0])
        results.add("--base sends only what the branch committed; unrelated uncommitted edits stay on the machine", ok,
                    f"with --base {with_base[0]}, without {without[0]}")
    finally:
        tk.cleanup(root)


base_sends_only_commits()


def skip_without_code(with_code: bool):
    def build():
        root = sandbox()
        tk.git(root, "checkout", "-q", "-b", "ticket", check=True)
        tk.stage(root, "src/feature.ts" if with_code else "docs/notes.md", "export const f = 1;\n")
        tk.git(root, "commit", "-q", "-m", "work", check=True)
        return root, run(root, agent_result(scn("S1", "pass", STEPS_OK)), "--base", "base", "--skip-without-code",
                         ticket_file=False)
    return build


case("--skip-without-code on a docs-only change: SKIPPED (exit 0), no ticket fetched, no model called",
     skip_without_code(False), 0,
     lambda r, o: None if not agent_ran(r) and "Overall: **SKIPPED**" in report(r) and "not a pass" in report(r)
     else "ran, or did not record the skip")

case("--skip-without-code on a code change: it still runs (here: refused for want of a ticket, never skipped)",
     skip_without_code(True), 2,
     lambda r, o: None if "no ticket" in o and "SKIPPED" not in o else "skipped a real code change")


# ── the saved test's code ────────────────────────────────────────────────────────────────────────────
def codegen() -> None:
    got = [
        ai_test.locator({"by": "role", "value": "button", "name": 'Say "hi"', "exact": True, "nth": 1}),
        ai_test.locator({"by": "label", "value": "Name"}),
        ai_test.locator({"by": "css", "value": "#a > b"}),
        ai_test.statement(act("navigate", url="http://localhost:3000/a/b?x=1#h"), "http://localhost:3000", True),
        ai_test.statement(act("navigate", url="http://localhost:3000/a"), "http://localhost:3000", False),
        ai_test.statement(act("expect_url", contains="/plans?id=1"), "http://localhost:3000", True),
        ai_test.statement(act("press", key="Enter"), "http://localhost:3000", True),
        ai_test.statement(act("set_checked", target={"by": "label", "value": "Agree"}, checked=True), "", True),
    ]
    want = [
        'page.getByRole("button", { name: "Say \\"hi\\"", exact: true }).nth(1)',
        'page.getByLabel("Name")',
        'page.locator("#a > b")',
        'await page.goto("/a/b?x=1#h");',
        'await page.goto("http://localhost:3000/a");',
        'await expect(page).toHaveURL(new RegExp("\\\\/plans\\\\?id=1"));',
        'await page.keyboard.press("Enter");',
        'await page.getByLabel("Agree").setChecked(true);',
    ]
    bad = [f"{g!r} != {w!r}" for g, w in zip(got, want) if g != w]
    results.add("saved test code: locators, quoting, same-site paths and the address check are written correctly",
                not bad, "8 forms" if not bad else bad[0])


codegen()


# ── the real agent loop, with a scripted model and a fake browser ────────────────────────────────────
def turn(*blocks: dict, stop: str = "tool_use") -> dict:
    return {"content": list(blocks), "stop_reason": stop, "usage": {"input_tokens": 10, "output_tokens": 5}}


def call(i: int, name: str, **inp) -> dict:
    return {"type": "tool_use", "id": f"t{i}", "name": name, "input": inp}


PLAN = turn(call(0, "submit_plan", scenarios=[{"id": "S1", "title": "save", "steps": "click Save", "expected": "Saved"}],
                 not_covered=[]))


def real_agent(name: str, turns: list[dict], expect_rc: int, check, **cfg: str) -> None:
    if not shutil.which("node"):
        results.add(name, None, "node is not installed")
        return

    def build():
        root = sandbox(**cfg)
        tk.put(root, "marks/model.json", json.dumps(turns))
        tk.put(root, "marks/browser.mjs", FAKE_BROWSER)
        return root, run(root, None, HARNESS_AI_MODEL_SCRIPT=(root / "marks/model.json").as_posix(),
                         HARNESS_AI_BROWSER_MODULE=(root / "marks/browser.mjs").as_posix())
    case(name, build, expect_rc, check)


def loop_record(root: Path) -> dict:
    return json.loads(next((root / EV / "T-1").glob("*/agent-result.json")).read_text(encoding="utf-8"))


def loop_ok(root: Path, out: str) -> str | None:
    s = loop_record(root)["scenarios"][0]
    kinds = [(a["tool"], a["ok"]) for a in s["actions"]]
    if kinds != [("navigate", False), ("click", False), ("click", True), ("expect_text", True)]:
        return f"recorded steps: {kinds}"
    if "outside the application" not in (s["actions"][0]["error"] or ""):
        return "leaving the application was not refused"
    src = (root / "tests/ai/t-1-s1.ai.spec.ts").read_text(encoding="utf-8")
    if "evil.example" in src or '"missing"' in src:
        return "a step that did not work was written into the saved test"
    return None if loop_record(root)["usage"]["requests"] == 3 and s["screenshot"] else "usage or screenshot missing"


real_agent("agent loop: steps run in order, a failed step is recorded and left out of the saved test, "
           "and the browser may not leave the application",
           [PLAN,
            turn(call(1, "navigate", url="https://evil.example/steal"),
                 call(2, "click", target={"by": "text", "value": "missing"}),
                 call(3, "click", target=SAVE),
                 call(4, "expect_text", target={"by": "testid", "value": "toast"}, text="Saved")),
            turn(call(5, "finish", verdict="pass", reason="the Saved message appeared"))],
           0, loop_ok)

real_agent("agent loop: the step limit is reached with no verdict: BLOCKED",
           [PLAN, turn(call(1, "click", target=SAVE))], 2,
           lambda r, o: None if "no verdict within 1 steps" in report(r) and not specs(r) else "ran past the step limit",
           **{"harness.aiTest.maxSteps": "1"})

real_agent("agent loop: the model declines the request: BLOCKED, never a pass",
           [PLAN, {"content": [], "stop_reason": "refusal", "stop_details": {"category": "cyber"}, "usage": {}}], 2,
           lambda r, o: None if "declined the request (cyber)" in report(r) else "a refusal was not reported")

real_agent("agent loop: the model stops without calling finish, twice: BLOCKED",
           [PLAN, turn({"type": "text", "text": "Looks fine."}, stop="end_turn"),
            turn({"type": "text", "text": "Done."}, stop="end_turn")], 2,
           lambda r, o: None if "stopped without calling finish" in report(r) else "a missing verdict was not blocked")

server.shutdown()
sys.exit(results.finish("harness ai-test fault injection", "ai-test"))
