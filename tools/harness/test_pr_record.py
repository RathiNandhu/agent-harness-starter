#!/usr/bin/env python3
"""Fault injection for `harness pr-record` and `harness pr-verify` (pr_record.py).

The claims under test:
  - the record is made only on committed code, script controls first, and the AI only if they pass;
  - the pipeline refuses a record that is missing, failing, stale, rebased away, or whose saved tests
    were not committed — and accepts one whose branch changed only the record and the saved tests,
    including when the pipeline tests a merge of the destination branch into the pull request.

Every case builds a throwaway repository and runs the real scripts. The script controls are the fake
tools from testkit; the AI agent is a stand-in that writes a prepared result. No model, no browser.

Run: python3 tools/harness/test_pr_record.py
Exit 0 = every case behaved as specified. Exit 1 = pr-record / pr-verify do not do what they claim.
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

FAKE_AGENT = r'''
import json, os, pathlib, sys
job = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
pathlib.Path(os.environ["AGENT_MARK"]).write_text("ran", encoding="utf-8")
act = lambda tool, **i: {"n": 1, "tool": tool, "input": i, "check": tool.startswith("expect_"), "ok": True, "error": None}
s = {"id": "S1", "title": "save shows Saved", "steps": "x", "expected": "Saved", "screenshot": None, "blocked": None,
     "actions": [act("click", target={"by": "role", "value": "button", "name": "Save"}),
                 act("expect_text", target={"by": "testid", "value": "toast"}, text="Saved")],
     "finish": {"verdict": "pass", "reason": "the AI saw Saved"}}
res = {"status": "ok", "reason": "", "model": "scripted", "plan": {"scenarios": [s], "dropped": 0, "notCovered": []},
       "scenarios": [s], "usage": {"requests": 2}}
(pathlib.Path(job["outDir"]) / "agent-result.json").write_text(json.dumps(res), encoding="utf-8")
'''


class Quiet(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.end_headers()

    def log_message(self, *_a):
        pass


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Quiet)
threading.Thread(target=server.serve_forever, daemon=True).start()
UP = f"http://127.0.0.1:{server.server_address[1]}"
FAILING_MUT = f"{tk.FAKE_CMD} mutation 4 6"   # 40%, under the 60% threshold
SAVED = "tests/ai/t-1-s1.ai.spec.ts"


def sandbox(**over: str) -> Path:
    def cfg(root: Path) -> dict[str, str]:
        base = {"harness.aiTest.baseUrl": UP, "harness.aiTest.replayCommand": f"{tk.PY} -c \"\""}
        base.update(over)
        return tk.full(root, **base)
    root = tk.sandbox(cfg)
    tk.put(root, "tools/fake_agent.py", FAKE_AGENT)
    tk.put(root, "ticket.txt", "AC1: Save shows Saved.\n")
    tk.git(root, "add", "-A", check=True)
    tk.git(root, "commit", "-q", "-m", "tools", check=True)
    tk.git(root, "branch", "-f", "base", check=True)
    tk.git(root, "checkout", "-q", "-b", "feat/T-1", check=True)
    tk.stage(root, "src/feature.ts", "export const feature = 1;\n")
    tk.git(root, "commit", "-q", "-m", "T-1 feature", check=True)
    return root


def env(root: Path) -> dict[str, str]:
    return {"HARNESS_AI_AGENT": f'{tk.PY} "{(root / "tools/fake_agent.py").as_posix()}"',
            "AGENT_MARK": (root / "marks/agent.txt").as_posix()}


def rec_cmd(root: Path, **extra: str) -> tuple[int, str]:
    (root / "marks").mkdir(exist_ok=True)
    return tk.run_script(root, "pr_record.py", "T-1", "--base", "base", "--ticket-file", "ticket.txt",
                         **{**env(root), **extra})


def verify(root: Path, head: str = "HEAD", base: str = "base") -> tuple[int, str]:
    return tk.run_script(root, "pr_record.py", "verify", "--ticket", "T-1", "--head", head, "--base", base)


def record_json(root: Path) -> dict:
    return json.loads((root / "qa-results/T-1.json").read_text(encoding="utf-8"))


def commit_record(root: Path, with_tests: bool = True) -> None:
    tk.git(root, "add", "qa-results", check=True)
    if with_tests:
        tk.git(root, "add", "tests/ai", check=True)
    tk.git(root, "commit", "-q", "-m", "T-1 record", check=True)


def case(name: str, body, expect_rc: int) -> None:
    root = None
    try:
        root = sandbox()
        rc, out, wrong = body(root)
        ok = rc == expect_rc and wrong is None
        results.add(name, ok, f"exit {rc}" + ("" if ok else f" (wanted {expect_rc}); {wrong or out.strip()[-400:]}"))
    finally:
        if root is not None:
            tk.cleanup(root)


# ── pr-record ────────────────────────────────────────────────────────────────────────────────────────
def record_pass(root):
    rc, out = rec_cmd(root)
    r = record_json(root)
    head = tk.git(root, "rev-parse", "HEAD").stdout.strip()
    wrong = None
    if r["overall"] != "PASS" or r["commit"] != head or r["aiTest"]["savedTests"] != [SAVED]:
        wrong = f"record: overall {r['overall']}, saved {r['aiTest']['savedTests']}"
    elif "AC1" in json.dumps(r) or "the AI saw Saved" in json.dumps(r):
        wrong = "the ticket text leaked into the record"
    elif not (root / "qa-results/T-1.md").is_file() or "git add" not in out:
        wrong = "no readable record, or no commit instructions"
    return rc, out, wrong


case("pr-record: script controls then the AI, on committed code: PASS, bound to HEAD, saved test listed", record_pass, 0)


def record_dirty(root):
    tk.put(root, "src/feature.ts", "export const feature = 2; // not committed\n")
    rc, out = rec_cmd(root)
    return rc, out, None if not (root / "qa-results").exists() and "uncommitted changes" in out else "recorded on dirty code"


case("pr-record: a code file with uncommitted edits is refused — no record, nothing runs", record_dirty, 2)


def record_dirty_untracked_ok(root):
    tk.put(root, "notes/scratch.txt", "local notes\n")
    rc, out = rec_cmd(root)
    return rc, out, None if record_json(root)["overall"] == "PASS" else "an untracked non-code file blocked the record"


case("pr-record: untracked local files that are not code do not block it", record_dirty_untracked_ok, 0)


def record_check_fails(root):
    cfg = (root / "qa.config.yaml").read_text(encoding="utf-8")
    import re
    cfg = re.sub(r"^harness\.mutation\.changedCommand:.*$", f"harness.mutation.changedCommand: {FAILING_MUT}", cfg, flags=re.M)
    tk.put(root, "qa.config.yaml", cfg)
    tk.git(root, "commit", "-q", "-am", "weaker", check=True)
    rc, out = rec_cmd(root)
    r = record_json(root)
    ran = (root / "marks/agent.txt").exists()
    return rc, out, None if r["overall"] == "FAIL" and r["aiTest"]["overall"] == "SKIPPED" and not ran else "AI ran after a failed check"


case("pr-record: script controls FAIL — the AI is not run, the record says FAIL", record_check_fails, 1)


def record_forced_skip(root):
    rc, out = rec_cmd(root, HARNESS_SKIP="1")
    return rc, out, None if record_json(root)["harnessCheck"]["overall"] == "BLOCKED" else "HARNESS_SKIP was recorded as OK"


case("pr-record: HARNESS_SKIP=1 never makes a passing record", record_forced_skip, 2)


# ── pr-verify ────────────────────────────────────────────────────────────────────────────────────────
def verify_pass(root):
    rec_cmd(root)
    commit_record(root)
    rc, out = verify(root)
    return rc, out, None if "Overall: **PASS**" in out else "did not pass"


case("pr-verify: the record plus the saved test committed on top: PASS", verify_pass, 0)


def verify_missing(root):
    rc, out = verify(root)
    return rc, out, None if "no record" in out else "missing record not named"


case("pr-verify: no record in the commit: BLOCKED", verify_missing, 2)


def verify_stale(root):
    rec_cmd(root)
    commit_record(root)
    tk.stage(root, "src/feature.ts", "export const feature = 3;\n")
    tk.git(root, "commit", "-q", "-m", "more work", check=True)
    rc, out = verify(root)
    return rc, out, None if "stale" in out and "src/feature.ts" in out else "a stale record was accepted"


case("pr-verify: code committed after the record: BLOCKED as stale, naming the file", verify_stale, 2)


def verify_failing_record(root):
    rec_cmd(root)
    r = record_json(root)
    r["aiTest"]["overall"] = "FAIL"
    r["overall"] = "FAIL"
    tk.put(root, "qa-results/T-1.json", json.dumps(r))
    commit_record(root)
    rc, out = verify(root)
    return rc, out, None if "AI ticket test: FAIL" in out else "a failing record was accepted"


case("pr-verify: a record that says FAIL: FAIL", verify_failing_record, 1)


def verify_tests_not_committed(root):
    rec_cmd(root)
    commit_record(root, with_tests=False)
    rc, out = verify(root)
    return rc, out, None if "not committed" in out else "missing saved test not caught"


case("pr-verify: a saved test listed in the record but not committed: BLOCKED", verify_tests_not_committed, 2)


def verify_rebased(root):
    rec_cmd(root)
    commit_record(root)
    tk.git(root, "commit", "-q", "--amend", "-m", "amended", check=True)        # the record's commit is still an ancestor
    tk.git(root, "reset", "-q", "--soft", "HEAD~2", check=True)                   # squash the branch: tested commit is gone
    tk.git(root, "commit", "-q", "-m", "squashed", check=True)
    rc, out = verify(root)
    return rc, out, None if "not part of this branch" in out else "a record for a rewritten commit was accepted"


case("pr-verify: the branch was squashed after recording: BLOCKED (tested commit not on the branch)", verify_rebased, 2)


def verify_merge_commit(root):
    rec_cmd(root)
    commit_record(root)
    tk.git(root, "checkout", "-q", "base", check=True)
    tk.stage(root, "src/other.ts", "export const other = 1;\n")
    tk.git(root, "commit", "-q", "-m", "someone else's work on the destination", check=True)
    tk.git(root, "checkout", "-q", "feat/T-1", check=True)
    tk.git(root, "merge", "-q", "--no-edit", "base", check=True)
    rc, out = verify(root)
    return rc, out, None if "Overall: **PASS**" in out else "the destination's own commits made the record stale"


case("pr-verify: the pipeline tests a merge of the destination into the PR: the destination's commits "
     "do not count against the record", verify_merge_commit, 0)


def verify_wrong_ticket(root):
    rec_cmd(root)
    commit_record(root)
    rc, out = tk.run_script(root, "pr_record.py", "verify", "--ticket", "T-2", "--head", "HEAD", "--base", "base")
    return rc, out, None if "no record" in out else "another ticket's record was accepted"


case("pr-verify: a record for a different ticket does not count", verify_wrong_ticket, 2)

server.shutdown()
sys.exit(results.finish("pr-record / pr-verify fault injection", "pr-record"))
