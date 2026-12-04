#!/usr/bin/env python3
"""Fault injection for the engine (run_test_depth.py): every verdict path, made real.

Each case builds a throwaway repository, stages a change, runs the real engine through its command
line, and asserts its EXACT exit code and the words that tell a reader what to do. See testkit.py.

Run: python3 tools/harness/test_test_depth.py
Exit 0 = every case behaved as specified. Exit 1 = the engine does not do what it claims.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import testkit as tk  # noqa: E402

results = tk.Results()
SRC = ("src/a.ts", "export const a = 2;\n")


def stage_source(root: Path) -> None:
    tk.stage(root, *SRC)


def run(root: Path, *extra: str) -> tuple[int, str]:
    return tk.run_script(root, "run_test_depth.py", "--mode", "precommit", "--staged", "--out", "out", *extra)


def controls(root: Path) -> list[dict]:
    return json.loads((root / "out" / "test-depth.json").read_text(encoding="utf-8"))


def case(name: str, config, expect: int, expect_text: str | None = None, *, change=stage_source,
         tooling: bool = True, after=None, args: tuple[str, ...] = ()) -> None:
    root = tk.sandbox(config, tooling=tooling)
    try:
        if change:
            change(root)
        rc, out = run(root, *args)
        ok, detail = rc == expect, f"exit {rc}" if rc == expect else f"exit {rc}, expected {expect}"
        if ok and expect_text and expect_text.lower() not in out.lower():
            ok, detail = False, f"exit {rc}, but never mentioned {expect_text!r}"
        if ok and after:
            why = after(root, out)
            if why:
                ok, detail = False, why
        results.add(name, ok, detail)
    finally:
        tk.cleanup(root)


def cfg(**over: str):
    return lambda root: tk.full(root, **over)


def expect_control(name: str, verdict: str):
    def check(root: Path, _out: str) -> str | None:
        got = next((c["verdict"] for c in controls(root) if c["name"] == name), "absent")
        return None if got == verdict else f"{name} control was {got}, expected {verdict}"
    return check


def mark(root: Path, name: str) -> str | None:
    p = tk.marks(root) / name
    return p.read_text(encoding="utf-8").strip() if p.exists() else None


# ── it must STAY QUIET, and say SKIPPED rather than PASS when nothing ran ─────────────────────────────
case("nothing staged runs no control and says SKIPPED, not PASS", tk.full, 0, "VERDICT=SKIPPED", change=None)
case("a docs-only change runs no control and says SKIPPED", tk.full, 0, "VERDICT=SKIPPED",
     change=lambda r: tk.stage(r, "README.md", "# edited\n"))
case("a tool-config-only change is not a code change", tk.full, 0, "VERDICT=SKIPPED",
     change=lambda r: tk.stage(r, "vite.config.ts", "export default {};\n"))
case("all three configured and healthy passes", tk.full, 0, "80.0%")
case("lint is not run or reported unless enabled", tk.full, 0, None, after=expect_control("lint", "absent"))

# ── nothing configured is BLOCKED, never skipped ───────────────────────────────────────────────────
case("code changed with no qa.config.yaml is BLOCKED", None, 2, "qa.config.yaml not found")
case("code changed with no commands configured is BLOCKED, not a pass", {}, 2, "no harness.mutation.command")
case("a missing property command alone blocks the run", cfg(**{"harness.property.command": ""}), 2,
     "no harness.property.command", after=expect_control("property-based", "BLOCKED"))
case("a missing fault-injection command alone blocks the run", cfg(**{"harness.faultInjection.command": ""}), 2,
     "no harness.faultInjection.command", after=expect_control("fault-injection", "BLOCKED"))
case("no mutation tooling in the tree is BLOCKED as unobtainable", tk.full, 2, "unobtainable", tooling=False)

# ── mutation ─────────────────────────────────────────────────────────────────────────────────────────
case("a score under the threshold FAILS and names the surviving mutants",
     cfg(**{"harness.mutation.changedCommand": f"{tk.FAKE_CMD} mutation 4 6"}), 1, "src/a.ts:100")
case("the threshold is configurable", cfg(**{"harness.mutation.threshold": "90"}), 1, "under the 90% threshold")


def old_report(root: Path) -> None:
    stage_source(root)
    p = tk.put(root, "reports/mutation/mutation.json",
               json.dumps({"files": {"src/a.ts": {"mutants": [{"status": "Killed"}]}}}))
    past = time.time() - 3600
    os.utime(p, (past, past))


NONE = f"{tk.FAKE_CMD} none"
case("a STALE report from an earlier run is BLOCKED, never read",
     cfg(**{"harness.mutation.changedCommand": NONE}), 2, "predates this run", change=old_report)
case("no report at all is BLOCKED", cfg(**{"harness.mutation.changedCommand": NONE}), 2, "no report at")
case("zero valid mutants is BLOCKED, not 100%",
     cfg(**{"harness.mutation.changedCommand": f"{tk.FAKE_CMD} mutation 0 0"}), 2, "zero valid mutants")
ZERO_SAID = f'{tk.FAKE_CMD} mutation 0 0 && echo "Instrumented 1 source file(s) with 0 mutant(s)"'
NOTHING = r"Instrumented [1-9]\d* source file\(s\) with 0 mutant\(s\)"
case("nothing to mutate, confirmed by the tool, and opted in: mutation SKIPPED, the run still PASSES on the others",
     cfg(**{"harness.mutation.changedCommand": ZERO_SAID, "harness.mutation.nothingToMutatePattern": NOTHING}),
     0, "nothing the mutation tool can change", after=expect_control("mutation", "SKIPPED"))
case("zero mutants but the tool does NOT confirm it found the files: still BLOCKED",
     cfg(**{"harness.mutation.changedCommand": f'{tk.FAKE_CMD} mutation 0 0 && echo "Found 0 of 40 file(s)"',
            "harness.mutation.nothingToMutatePattern": NOTHING}), 2, "zero valid mutants")
case("zero mutants on a FULL run (no changedCommand): still BLOCKED even when opted in",
     cfg(**{"harness.mutation.changedCommand": "", "harness.mutation.command": ZERO_SAID,
            "harness.mutation.nothingToMutatePattern": NOTHING}), 2, "zero valid mutants")
case("zero mutants and the tool exited non-zero: still BLOCKED",
     cfg(**{"harness.mutation.changedCommand": ZERO_SAID + " && exit 3",
            "harness.mutation.nothingToMutatePattern": NOTHING}), 2, "zero valid mutants")
case("a malformed mutation report is BLOCKED, not a crash",
     cfg(**{"harness.mutation.changedCommand": f"{tk.FAKE_CMD} badjson"}), 2, "not a mutation-testing-report")
case("a non-numeric threshold is BLOCKED", cfg(**{"harness.mutation.threshold": "high"}), 2, "not a number")


# ── mutation scope follows the change ──────────────────────────────────────────────────────────────
def source_tests_and_config(root: Path) -> None:
    stage_source(root)
    tk.stage(root, "src/a.test.ts", "// test edit\n")
    tk.stage(root, "src/a.stories.ts", "export default {};\n")
    for name in (".eslintrc.js", "vite.config.ts"):
        tk.stage(root, name, "module.exports = {};\n")


def only_changed_source(root: Path, _out: str) -> str | None:
    got = mark(root, "changed.txt")
    if got != "src/a.ts":
        return f"changedCommand received {got!r}, expected 'src/a.ts' only"
    return None if mark(root, "full.txt") is None else "the full command also ran"


case("a source change passes ONLY changed product source (not tests, stories or tool config) to changedCommand",
     tk.full, 0, "1 changed file(s)", change=source_tests_and_config, after=only_changed_source)


def stage_test_only(root: Path) -> None:
    tk.stage(root, "src/a.test.ts", "// stronger test\n")


def ran_only(which: str):
    def check(root: Path, _out: str) -> str | None:
        for name in ("changed.txt", "full.txt", "testonly.txt"):
            ran = mark(root, name) is not None
            if ran != (name == which):
                return f"{name} {'ran' if ran else 'did not run'}; expected only {which}"
        return None
    return check


case("a TEST-ONLY change triggers a run and uses testOnlyCommand", tk.full, 0, "test-only change",
     change=stage_test_only, after=ran_only("testonly.txt"))
case("a test-only change with no testOnlyCommand falls back to the FULL command",
     cfg(**{"harness.mutation.testOnlyCommand": ""}), 0, "test-only change",
     change=stage_test_only, after=ran_only("full.txt"))
case("a source change with no changedCommand falls back to the FULL command, and says so",
     cfg(**{"harness.mutation.changedCommand": ""}), 0, "no changedCommand configured", after=ran_only("full.txt"))

# ── property-based and fault injection (JUnit) ─────────────────────────────────────────────────────
case("a property counterexample FAILS and shows it",
     cfg(**{"harness.property.command": f"{tk.FAKE_CMD} junit reports/property/junit.xml 4 1 0 --rc 1"}),
     1, "Counterexample: [0]")
case("a fault the product did not survive FAILS and names the case",
     cfg(**{"harness.faultInjection.command": f"{tk.FAKE_CMD} junit reports/fault-injection/junit.xml 2 1 0 --rc 1"}),
     1, "1 of 3 failed: law breaks 0")
case("zero executed (all skipped) is BLOCKED, not a pass",
     cfg(**{"harness.property.command": f"{tk.FAKE_CMD} junit reports/property/junit.xml 0 0 4"}), 2,
     "zero property tests executed")
case("all cases passing but the runner exiting non-zero is BLOCKED",
     cfg(**{"harness.faultInjection.command": f"{tk.FAKE_CMD} junit reports/fault-injection/junit.xml 3 0 0 --rc 1"}),
     2, "outside any recorded case")
case("a command that runs past its time limit is BLOCKED",
     cfg(**{"harness.property.command": f"{tk.FAKE_CMD} sleep 10", "harness.testDepth.timeoutMinutes": "0.03"}),
     2, "timed out")

SETUP = f"{tk.FAKE_CMD} junitsetup reports/fault-injection/junit.xml --rc 1"
case("WITHOUT a case pattern, a failed login setup is (wrongly) a product FAIL — the reason the pattern exists",
     cfg(**{"harness.faultInjection.command": SETUP}), 1, "authenticate")
case("WITH a case pattern, a failed setup and zero fault tests run is BLOCKED, naming the setup",
     cfg(**{"harness.faultInjection.command": SETUP, "harness.faultInjection.casePattern": '"@fault"'}),
     2, "setup outside them failed first")
case("WITH a case pattern, only matching cases are evidence (a failing unrelated case is not counted)",
     cfg(**{"harness.faultInjection.command": f"{tk.FAKE_CMD} junitmixed reports/fault-injection/junit.xml",
            "harness.faultInjection.casePattern": "@fault"}), 0, "1 fault-injection tests executed")
case("an invalid case pattern is BLOCKED, not a crash",
     cfg(**{"harness.faultInjection.casePattern": "(unclosed"}), 2, "not a valid regex")

# ── lint (extra control) ───────────────────────────────────────────────────────────────────────────
case("lint enabled and clean passes alongside the three",
     cfg(**{"harness.lint.enabled": "true", "harness.lint.command": f"{tk.FAKE_CMD} lintok"}), 0,
     "none above the baseline", after=expect_control("lint", "PASS"))
case("lint above the baseline FAILS and lists the new (file, rule) pairs",
     cfg(**{"harness.lint.enabled": "true", "harness.lint.command": f"{tk.FAKE_CMD} lintfail --rc 1"}), 1,
     "src/a.ts: no-undef", after=expect_control("lint", "FAIL"))
case("a lint command that could not run is BLOCKED, not a pass",
     cfg(**{"harness.lint.enabled": "true", "harness.lint.command": f"{tk.FAKE_CMD} none --rc 2"}), 2,
     "lint could not run", after=expect_control("lint", "BLOCKED"))
case("lint enabled with no command is BLOCKED",
     cfg(**{"harness.lint.enabled": "true"}), 2, "no harness.lint.command")

# ── arguments ──────────────────────────────────────────────────────────────────────────────────────
case("--only runs just the named control", cfg(**{"harness.mutation.changedCommand": f"{tk.FAKE_CMD} mutation 0 9"}),
     0, None, args=("--only", "property-based"),
     after=lambda r, _o: None if [c["name"] for c in controls(r)] == ["property-based"] else "other controls ran")


def bad_arguments() -> None:
    root = tk.sandbox(tk.full)
    try:
        rc, out = tk.run_script(root, "run_test_depth.py", "ticket", "X-1", "--out", "out")
        ok = rc == 2 and "VERDICT=BLOCKED" in out
        results.add("the removed ticket/regression modes are refused as BLOCKED", ok, f"exit {rc}")
    finally:
        tk.cleanup(root)


bad_arguments()

sys.exit(results.finish("engine fault injection", "The engine"))
