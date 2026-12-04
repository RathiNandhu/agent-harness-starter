#!/usr/bin/env python3
"""Fault injection for `harness second-model` (second_model.py).

The claims under test: no configured model (or a Claude model) never yields a verdict; the model is held
to the application's own site and to its own folder; the verdict per criterion comes from Playwright's
result file and the criteria list comes from the developer's committed plan; the scripted stand-in
always labels itself.

Playwright's tool server and `npx playwright test` are replaced by small stand-ins (HARNESS_SECOND_TOOL_SERVER,
HARNESS_SECOND_RUN_CMD). No model, no browser.

Run: python3 tools/harness/test_second_model.py
Exit 0 = every case behaved as specified. Exit 1 = second-model does not do what it claims.
"""

from __future__ import annotations

import http.server
import json
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import testkit as tk  # noqa: E402

results = tk.Results()
F = "tests/ai-second/t-1"

FAKE_SERVER = r'''
import json, sys, pathlib
TOOLS = ["planner_setup_page", "planner_save_plan", "generator_setup_page", "generator_write_test",
         "browser_navigate", "browser_snapshot"]
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    m, p = msg["method"], msg.get("params", {})
    if m == "initialize":
        res = {"protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "fake"}}
    elif m == "tools/list":
        res = {"tools": [{"name": t, "description": t, "inputSchema": {"type": "object"}} for t in TOOLS]}
    else:
        name, a = p["name"], p.get("arguments", {})
        text = "ok"
        if name in ("planner_save_plan", "generator_write_test"):
            f = pathlib.Path(a["fileName"]); f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(a.get("code", "# plan"), encoding="utf-8")
        if name == "browser_navigate":
            text = "navigated to " + a.get("url", "")
        res = {"content": [{"type": "text", "text": text}]}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": res}) + "\n"); sys.stdout.flush()
'''

FAKE_RUN = r'''
import json, os, pathlib, sys
rows = json.loads(os.environ.get("FAKE_RESULTS", '[["[AC1] a", "ai-second/t-1/ac1.spec.ts", "passed"], ["[AC2] b", "ai-second/t-1/ac2.spec.ts", "passed"]]'))
suites = [{"specs": [{"title": t, "file": f, "tests": [{"status": "expected", "results": [{"status": s}]}]}]} for t, f, s in rows]
pathlib.Path(os.environ["PLAYWRIGHT_JSON_OUTPUT_NAME"]).write_text(json.dumps({"suites": suites}), encoding="utf-8")
print("ran")
'''

AGENT = "---\nname: {n}\ntools: Read, mcp__playwright-test__planner_setup_page, mcp__playwright-test__planner_save_plan, " \
        "mcp__playwright-test__generator_setup_page, mcp__playwright-test__generator_write_test, " \
        "mcp__playwright-test__browser_navigate\n---\nYou are the {n}.\n"


class Quiet(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.end_headers()

    def log_message(self, *_a):
        pass


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Quiet)
threading.Thread(target=server.serve_forever, daemon=True).start()
UP = f"http://127.0.0.1:{server.server_address[1]}"


def turns(extra_plan=(), extra_gen=()):
    return [
        {"tool_calls": [{"name": "planner_setup_page", "args": {}}, *extra_plan,
                        {"name": "planner_save_plan", "args": {"fileName": f"{F}/plan.md"}}]},
        {"text": "planned"},
        {"tool_calls": [*extra_gen,
                        {"name": "generator_write_test", "args": {"fileName": f"{F}/ac1.spec.ts", "code": "// [AC1]"}},
                        {"name": "generator_write_test", "args": {"fileName": f"{F}/ac2.spec.ts", "code": "// [AC2]"}}]},
        {"text": "written"},
        {"tool_calls": [{"name": "run_tests", "args": {}}]},
        {"text": "ran"},
    ]


def sandbox(provider: str = "scripted", plan: bool = True, **over: str) -> Path:
    def cfg(root: Path) -> dict[str, str]:
        base = {"harness.aiTest.baseUrl": UP, "harness.aiTest.playwrightDir": "e2e",
                "harness.secondModel.provider": provider}
        base.update(over)
        return tk.full(root, **base)
    root = tk.sandbox(cfg)
    tk.put(root, "tools/fake_server.py", FAKE_SERVER)
    tk.put(root, "tools/fake_run.py", FAKE_RUN)
    tk.put(root, "e2e/.mcp.json", '{"mcpServers": {"playwright-test": {"command": "unused", "args": []}}}')
    for n in ("playwright-test-planner", "playwright-test-generator"):
        tk.put(root, f"e2e/.claude/agents/{n}.md", AGENT.format(n=n))
    if plan:
        tk.put(root, "e2e/tests/ai/t-1/plan.md", "# plan\n## Acceptance criteria\n- AC1: a\n- AC2: b\n")
    return root


def run(root: Path, script: list, **env: str) -> tuple[int, str, dict]:
    sp = root / "marks" / "script.json"
    sp.parent.mkdir(exist_ok=True)
    sp.write_text(json.dumps(script), encoding="utf-8")
    out_file = root / "marks" / "second.json"
    extra = {"HARNESS_SECOND_SCRIPT": sp.as_posix(),
             "HARNESS_SECOND_TOOL_SERVER": f'{tk.PY} "{(root / "tools/fake_server.py").as_posix()}"',
             "HARNESS_SECOND_RUN_CMD": f'{tk.PY} "{(root / "tools/fake_run.py").as_posix()}"'}
    extra.update(env)
    rc, out = tk.run_script(root, "second_model.py", "T-1", "--out", out_file.as_posix(), **extra)
    res = json.loads(out_file.read_text(encoding="utf-8")) if out_file.is_file() else {}
    return rc, out, res


def transcript(root: Path) -> str:
    t = sorted((root / "qa-evidence" / "second-model" / "T-1").glob("*/transcript.json"))
    return t[-1].read_text(encoding="utf-8") if t else ""


def case(name, body, expect_rc, **kw):
    root = None
    try:
        root = sandbox(**kw)
        rc, out, wrong = body(root)
        ok = rc == expect_rc and wrong is None
        results.add(name, ok, f"exit {rc}" + ("" if ok else f" (wanted {expect_rc}); {wrong or out.strip()[-400:]}"))
    finally:
        if root is not None:
            tk.cleanup(root)


def happy(root):
    rc, out, res = run(root, turns())
    wrong = None if res.get("overall") == "PASS" and res.get("provider") == "scripted" \
        and [a["ac"] for a in res["acs"]] == ["AC1", "AC2"] else f"result {res}"
    return rc, out, wrong


case("the stand-in plans, writes and runs through the tool server: PASS per criterion, labelled 'scripted'", happy, 0)


def failing(root):
    rc, out, res = run(root, turns(), FAKE_RESULTS=json.dumps([["[AC1] a", "ai-second/t-1/ac1.spec.ts", "passed"],
                                                                ["[AC2] b", "ai-second/t-1/ac2.spec.ts", "failed"]]))
    return rc, out, None if res.get("overall") == "FAIL" else f"result {res.get('overall')}"


case("a test fails in Playwright's result file: FAIL", failing, 1)


def guards(root):
    rc, out, res = run(root, turns(
        extra_plan=[{"name": "browser_navigate", "args": {"url": "https://elsewhere.example/"}}],
        extra_gen=[{"name": "generator_write_test", "args": {"fileName": "tests/outside.spec.ts", "code": "x"}}]))
    t = transcript(root)
    wrong = None
    if "outside the application" not in t:
        wrong = "navigating off the application was not refused"
    elif "write only inside" not in t or (root / "e2e/tests/outside.spec.ts").exists():
        wrong = "a write outside the second-model folder was not refused"
    return rc, out, wrong


case("the model may not leave the application or write outside its own folder", guards, 0)


def no_provider(root):
    rc, out, res = run(root, turns())
    return rc, out, None if "no second model is configured" in out else "ran with no model"


case("no second model configured: BLOCKED, nothing runs", no_provider, 2, provider="")
case("a Claude model as the second model: BLOCKED",
     lambda r: (lambda x: (x[0], x[1], None if "different model than Claude" in x[1] else "accepted Claude"))(run(r, turns())),
     2, provider="anthropic")
case("a provider with no adapter yet: BLOCKED",
     lambda r: (lambda x: (x[0], x[1], None if "has no adapter yet" in x[1] else "ran an unknown provider"))(run(r, turns())),
     2, provider="some-new-ai")
case("no committed plan (the developer's tests are not on the branch): BLOCKED",
     lambda r: (lambda x: (x[0], x[1], None if "no acceptance criteria in the committed plan" in x[1] else "ran without the AC list"))(run(r, turns())),
     2, plan=False)


def wrote_nothing(root):
    script = turns()
    script[2] = {"text": "I will not write tests"}
    rc, out, res = run(root, script)
    return rc, out, None if "wrote no tests" in out else "passed without tests"


case("the model writes no tests: BLOCKED", wrote_nothing, 2)


def never_ran(root):
    script = turns()
    script[4] = {"text": "skipping the run"}
    rc, out, res = run(root, script)
    return rc, out, None if "never ran the tests" in out else "passed without running"


case("the model never runs the tests: BLOCKED", never_ran, 2)


def bad_host(root):
    rc, out, res = run(root, turns())
    return rc, out, None if "allowedHosts" in out else "tested a host that is not allowed"


case("an application host that is not allowed: BLOCKED", bad_host, 2, **{"harness.aiTest.baseUrl": "https://qa.example.com"})

server.shutdown()
sys.exit(results.finish("second-model fault injection", "second-model"))
