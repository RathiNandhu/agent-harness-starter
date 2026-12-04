#!/usr/bin/env python3
"""Fault injection for `harness pr-verify` (pr_check.py): the pipeline's check of the result record.

Each case builds a branch the way the commit hook leaves it (code, reviewed tests and the record in
one commit), then changes one thing — no record, an edited record, code after the record, a failing
record, a merge from the destination — and asserts the exact verdict.

Run: python3 tools/harness/test_pr_check.py
Exit 0 = every case behaved as specified. Exit 1 = pr-verify does not do what it claims.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import testkit as tk  # noqa: E402
import changed  # noqa: E402

results = tk.Results()
REC = "qa-results/T-1.json"
SPEC = "e2e/tests/ai/t-1/ac1.spec.ts"


def record(root: Path, tested: str, overall: str = "PASS", ai: str = "PASS", specs=(SPEC,), schema: str = "2.0") -> None:
    rec = {"schemaVersion": schema, "kind": "pr-record", "ticket": "T-1", "testedTree": tested,
           "recordedAt": "2026-12-04T00:00:00Z",
           "harnessCheck": {"overall": "PASS", "controls": []},
           "aiTest": {"overall": ai, "by": "test", "specFiles": list(specs), "acs": [{"ac": "AC1", "verdict": ai}]},
           "overall": overall}
    tk.put(root, REC, json.dumps(rec))


def hook_commit(root: Path, code: str = "export const a = 2;\n", **rec_kw) -> None:
    """What a passing commit through the hook leaves: code + tests + a record bound to that code."""
    tk.stage(root, "src/a.ts", code)
    tk.stage(root, SPEC, "test('[AC1] x', () => {});\n")
    tested = changed.tree_without(root, tk.git(root, "write-tree").stdout.strip(), [REC])
    record(root, tested, **rec_kw)
    tk.git(root, "add", REC, check=True)
    tk.git(root, "commit", "-q", "-m", "T-1 change", check=True)


def branch() -> Path:
    root = tk.sandbox(tk.full)
    tk.git(root, "checkout", "-q", "-b", "feat/T-1", check=True)
    return root


def verify(root: Path) -> tuple[int, str]:
    return tk.run_script(root, "pr_check.py", "--ticket", "T-1", "--head", "HEAD", "--base", "base")


def case(name: str, build, expect_rc: int, needle: str) -> None:
    root = None
    try:
        root = branch()
        build(root)
        rc, out = verify(root)
        ok = rc == expect_rc and needle in out
        results.add(name, ok, f"exit {rc}" + ("" if ok else f" (wanted {expect_rc} and '{needle}'); {out.strip()[-400:]}"))
    finally:
        if root is not None:
            tk.cleanup(root)


case("a record added by the hook with the code: PASS", hook_commit, 0, "Overall: **PASS**")
case("a pull request with no code: SKIPPED", lambda r: (tk.stage(r, "README.md", "# docs\n"),
                                                        tk.git(r, "commit", "-q", "-m", "docs", check=True)), 0,
     "Overall: **SKIPPED**")


def no_record(root):
    tk.stage(root, "src/a.ts", "export const a = 2;\n")
    tk.git(root, "commit", "-q", "-m", "no hook", check=True)


case("code without a record (hook off or --no-verify): BLOCKED", no_record, 2, "no result record")
case("an old-format record: BLOCKED", lambda r: hook_commit(r, schema="1.0"), 2, "not a version-2 record")


def edited(root):
    hook_commit(root)
    rec = json.loads((root / REC).read_text(encoding="utf-8"))
    rec["testedTree"] = "0" * 40
    tk.put(root, REC, json.dumps(rec))
    tk.git(root, "commit", "-qam", "edit record", check=True)


case("a record edited by hand (not bound to its commit's code): BLOCKED", edited, 2, "does not match the code")


def stale(root):
    hook_commit(root)
    tk.stage(root, "src/a.ts", "export const a = 3;\n")
    tk.git(root, "commit", "-q", "--no-verify", "-m", "more code", check=True)


case("code committed after the record: BLOCKED as stale, naming the file", stale, 2, "src/a.ts")


def docs_after(root):
    hook_commit(root)
    tk.stage(root, "README.md", "# more docs\n")
    tk.git(root, "commit", "-q", "-m", "docs", check=True)


case("only docs committed after the record: still PASS", docs_after, 0, "Overall: **PASS**")
case("a record that says the AI test failed: FAIL", lambda r: hook_commit(r, overall="FAIL", ai="FAIL"), 1,
     "AI ticket test: FAIL")
case("a test named in the record is missing: BLOCKED",
     lambda r: hook_commit(r, specs=(SPEC, "e2e/tests/ai/t-1/gone.spec.ts")), 2, "gone.spec.ts")


def merged_dest(root):
    hook_commit(root)
    tk.git(root, "checkout", "-q", "base", check=True)
    tk.stage(root, "src/other.ts", "export const other = 1;\n")
    tk.git(root, "commit", "-q", "-m", "destination work", check=True)
    tk.git(root, "checkout", "-q", "feat/T-1", check=True)
    tk.git(root, "merge", "-q", "--no-edit", "base", check=True)


case("the destination merged into the branch after the record: its code does not count, PASS", merged_dest, 0,
     "Overall: **PASS**")


def second_commit(root):
    hook_commit(root)
    hook_commit(root, code="export const a = 4;\n")   # the old record is in the tree when the new one is made


case("a second commit for the same ticket replaces the record: PASS", second_commit, 0, "Overall: **PASS**")


def bad_ticket(root):
    pass


root = branch()
try:
    rc, out = tk.run_script(root, "pr_check.py", "--ticket", "../x", "--head", "HEAD")
    results.add("an unusable ticket id is refused", rc == 2 and "not a usable ticket id" in out, f"exit {rc}")
finally:
    tk.cleanup(root)

sys.exit(results.finish("pr-verify fault injection", "pr-verify"))
