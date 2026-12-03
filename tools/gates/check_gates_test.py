#!/usr/bin/env python3
"""Fault injection for the mutation preflight (check_mutation_applicability.py).

**A gate nobody has watched fail is a comment.** It is very easy to write a check that always passes —
a typo in a glob, an exception swallowed, a condition inverted — and a gate that always passes is
indistinguishable from a codebase that is always correct. So each case below **makes the situation
real** in a throwaway repository (adds the source file, adds or withholds the tool config) and asserts
the gate's **exact exit code**.

The pre-commit harness uses this gate's rules twice: its notion of "product source" decides whether a
commit changes code at all (tools/harness/changed.py), and `mutation_config()` is the preflight that
reports BLOCKED when no mutation tool is configured. Both are pinned here.

Run: python3 tools/gates/check_gates_test.py
Exit 0 = every case behaved as specified. Exit 1 = the gate does not do what it claims.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

KIT = Path(__file__).resolve().parents[2]
GATE = "check_mutation_applicability.py"

results: list[tuple[str, bool, str]] = []


def sandbox() -> Path:
    """A throwaway repo containing only what the gate needs to reach a verdict."""
    tmp = Path(tempfile.mkdtemp(prefix="harness-gate-"))
    (tmp / ".git").mkdir()  # repo_root() walks up for this
    (tmp / "tools" / "gates").mkdir(parents=True)
    for g in (GATE, "harness.py"):
        shutil.copy2(KIT / "tools" / "gates" / g, tmp / "tools" / "gates" / g)
    return tmp


def run(root: Path) -> tuple[int, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("QA_PROJECT_ROOT", "HARNESS_PROJECT_ROOT")}
    p = subprocess.run(
        [sys.executable, str(root / "tools" / "gates" / GATE)],
        cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace",
        env={**env, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    return p.returncode, p.stdout + p.stderr


def case(name: str, mutate, expect: int, expect_text: str | None = None) -> None:
    tmp = sandbox()
    try:
        mutate(tmp)
        rc, out = run(tmp)
        ok = rc == expect
        detail = f"exit {rc}" if ok else f"exit {rc}, expected {expect}"
        if ok and expect_text and expect_text.lower() not in out.lower():
            ok, detail = False, f"exit {rc}, but never mentioned {expect_text!r}"
        results.append((name, ok, detail))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def put(root: Path, rel: str, body: str = "export const f = 1;\n") -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")


# ── it must STAY QUIET ───────────────────────────────────────────────────────────────────────────────
case("no source is NOT APPLICABLE, and names the trigger", lambda t: None, 0, "trigger")
case("source WITH mutation config passes", lambda t: (put(t, "src/a.ts"), put(t, "stryker.config.json", "{}")), 0)
case("a TEST file alone does not trip it (mutating a test is meaningless)",
     lambda t: put(t, "src/a.test.ts", "test('x',()=>{});\n"), 0, "not applicable")
# A pytest-style PREFIXED test file (test_foo.py has no matching suffix) must not count as product
# source either.
case("a pytest-PREFIXED test file alone does not trip it",
     lambda t: put(t, "src/test_a.py", "def test_x(): pass\n"), 0, "not applicable")
case("a dependency directory is NOT counted as product source",
     lambda t: put(t, "node_modules/pkg/index.js"), 0, "not applicable")
case("the HARNESS's own scripts are not counted as product source",
     lambda t: put(t, "tools/helper.py", "x = 1\n"), 0, "not applicable")

# ── it must FIRE ─────────────────────────────────────────────────────────────────────────────────────
case("source with no mutation config is rejected", lambda t: put(t, "src/a.ts"), 1, "unobtainable")
case("source in an UNCONVENTIONAL directory is still found",
     lambda t: put(t, "internal/service/a.ts"), 1, "unobtainable")
case("source in ANY supported language is found, not just TypeScript",
     lambda t: put(t, "cmd/main.go", "package main\n"), 1, "unobtainable")

# ── tool-specific configuration ──────────────────────────────────────────────────────────────────────
# A Java project's build file is present regardless of whether mutation testing was ever configured,
# so presence alone must not satisfy the gate — it needs the pitest plugin actually declared.
case("a pom.xml with no pitest plugin does not satisfy Java mutation config",
     lambda t: (put(t, "src/A.java", "class A {}\n"), put(t, "pom.xml", "<project></project>\n")),
     1, "unobtainable")
case("a pom.xml declaring the pitest plugin satisfies Java mutation config",
     lambda t: (put(t, "src/A.java", "class A {}\n"),
                put(t, "pom.xml", "<project><plugin>org.pitest</plugin></project>\n")), 0)
# gates.config.json is the settings file this gate reads instead of requiring an edit to the script.
case("gates.config.json's configCandidates satisfies mutation config without editing the script",
     lambda t: (put(t, "src/a.rs", "fn main() {}\n"),
                put(t, "tools/gates/gates.config.json",
                    json.dumps({"mutationApplicability": {"configCandidates": ["my-tool.yml"]}})),
                put(t, "my-tool.yml", "")), 0)

# ── verdict ──────────────────────────────────────────────────────────────────────────────────────────
for s in (sys.stdout, sys.stderr):
    try:
        s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
print("gate fault injection — every case makes the situation real\n")
failed = 0
for name, ok, detail in results:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}  ({detail})")
    failed += 0 if ok else 1

print()
if failed:
    print(f"{failed} of {len(results)} case(s) did not behave as specified.", file=sys.stderr)
    print("The gate does not do what it claims. Fix the GATE, never this suite.", file=sys.stderr)
    sys.exit(1)

print(f"all {len(results)} cases behaved as specified — the gate fires on a real gap and stays quiet "
      "when it should.")
sys.exit(0)
