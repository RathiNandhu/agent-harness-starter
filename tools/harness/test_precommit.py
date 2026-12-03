#!/usr/bin/env python3
"""Fault injection for the pre-commit check (precommit.py, evidence.py, changed.py, the hook).

Each case builds a throwaway repository, stages a real change, runs the real check (or a real
`git commit` through the real hook), and asserts the exit code, whether the commit happened, and what
the evidence says. See testkit.py for the fake tools.

Run: python3 tools/harness/test_precommit.py
Exit 0 = every case behaved as specified. Exit 1 = the harness does not do what it claims.
Exit 3 = a case could not run here (for example node is not installed) — not a pass for that case.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import testkit as tk  # noqa: E402

results = tk.Results()
EV = "qa-evidence"
HOOKS = (tk.KIT / ".githooks").as_posix()


def tree_of(root: Path) -> str:
    return tk.git(root, "write-tree").stdout.strip()


def record(root: Path, tree: str | None = None) -> dict:
    return json.loads((root / EV / f"{tree or tree_of(root)}.json").read_text(encoding="utf-8"))


def check(root: Path, *args: str, **env: str) -> tuple[int, str]:
    return tk.run_script(root, "precommit.py", *args, **env)


def stage_source(root: Path) -> None:
    tk.stage(root, "src/a.ts", "export const a = 2;\n")


def cfg(**over: str):
    return lambda root: tk.full(root, **over)


def case(name: str, config, expect: int, *, change=stage_source, overall: str | None = None,
         trigger: str | None = None, text: str | None = None, after=None, tooling: bool = True,
         env: dict | None = None, args: tuple[str, ...] = ()) -> None:
    """Run the check after `change`. `text` must appear in the evidence .md (what a person reads)."""
    root = tk.sandbox(config, tooling=tooling)
    try:
        if change:
            change(root)
        tree = tree_of(root)
        rc, out = check(root, *args, **(env or {}))
        ok, detail = rc == expect, f"exit {rc}" if rc == expect else f"exit {rc}, expected {expect}: {out[-300:]}"
        rec = None
        if ok:
            try:
                rec = record(root, tree)
            except (OSError, ValueError) as exc:
                ok, detail = False, f"no readable evidence for the staged tree: {exc}"
        if ok and overall and rec["overall"] != overall:
            ok, detail = False, f"evidence overall {rec['overall']}, expected {overall}"
        if ok and trigger and rec["trigger"] != trigger:
            ok, detail = False, f"evidence trigger {rec['trigger']}, expected {trigger}"
        if ok and text:
            md = (root / EV / f"{tree}.md").read_text(encoding="utf-8")
            if text.lower() not in md.lower():
                ok, detail = False, f"evidence never mentioned {text!r}"
        if ok and after:
            why = after(root, rec, out)
            if why:
                ok, detail = False, why
        results.add(name, ok, detail)
    finally:
        tk.cleanup(root)


def mark(root: Path, name: str) -> str | None:
    p = tk.marks(root) / name
    return p.read_text(encoding="utf-8").strip() if p.exists() else None


# ── no code change: allowed, and recorded as SKIPPED — never PASS ────────────────────────────────────
case("a docs-only commit is allowed, recorded as no-code-change / SKIPPED", tk.full, 0,
     change=lambda r: tk.stage(r, "README.md", "# edited\n"), overall="SKIPPED", trigger="no-code-change",
     text="SKIPPED is not a pass",
     after=lambda r, rec, _o: None if rec["controls"] == [] and mark(r, "changed.txt") is None else "a control ran")
case("nothing staged is SKIPPED", tk.full, 0, change=None, overall="SKIPPED", trigger="no-code-change",
     text="nothing is staged")
case("a lockfile / tool-config-only commit is SKIPPED", tk.full, 0, overall="SKIPPED", trigger="no-code-change",
     change=lambda r: (tk.stage(r, "package-lock.json", "{}\n"), tk.stage(r, "vite.config.ts", "export default {};\n")))


def delete_source(root: Path) -> None:
    tk.git(root, "rm", "-q", "src/a.ts", check=True)


case("a deletion-only commit (no source left to test) is SKIPPED, with the reason", tk.full, 0,
     change=delete_source, overall="SKIPPED", trigger="no-code-change", text="deletions only")
case("a code commit with NO qa.config.yaml is BLOCKED, but a docs commit there is still allowed", None, 0,
     change=lambda r: tk.stage(r, "README.md", "# edited\n"), overall="SKIPPED")


# ── code change, all controls pass ───────────────────────────────────────────────────────────────────
def pass_checks(root: Path, rec: dict, _out: str) -> str | None:
    if rec["inputDigest"] != f"git-tree:{tree_of(root)}":
        return f"digest {rec['inputDigest']} is not git write-tree ({tree_of(root)})"
    if [c["name"] for c in rec["controls"]] != ["mutation", "property-based", "fault-injection"]:
        return f"controls were {[c['name'] for c in rec['controls']]}"
    if rec["changedFiles"] != ["src/a.ts"]:
        return f"changedFiles {rec['changedFiles']}"
    staged = tk.git(root, "diff", "--cached", "--name-only").stdout.split()
    if any(f.startswith(EV) for f in staged):
        return "evidence was staged by the check"
    if EV in tk.git(root, "status", "--porcelain").stdout:
        return "evidence shows up in git status (it must ignore itself)"
    for c in rec["controls"]:
        if not c["evidencePath"] or not (root / c["evidencePath"]).is_file():
            return f"{c['name']} evidence file {c['evidencePath']!r} does not exist"
    if not rec["logs"] or not all((root / p).is_file() for p in rec["logs"]):
        return "logs listed in the evidence do not exist"
    if not (root / EV / "latest.md").is_file():
        return "latest.md was not written"
    return None


case("a code commit with every control passing is allowed; evidence is PASS, untracked, digest = write-tree",
     tk.full, 0, overall="PASS", trigger="code-change", text="80.0% (8/10)", after=pass_checks)

# ── code change, a control fails: refused, and the evidence says what ────────────────────────────────
case("a surviving mutant refuses the commit, and the evidence names the mutant",
     cfg(**{"harness.mutation.changedCommand": f"{tk.FAKE_CMD} mutation 4 6"}), 1, overall="FAIL",
     text="src/a.ts:100 ConditionalExpression (Survived)")
case("a property counterexample refuses the commit, and the evidence contains it",
     cfg(**{"harness.property.command": f"{tk.FAKE_CMD} junit reports/property/junit.xml 4 1 0 --rc 1"}), 1,
     overall="FAIL", text="Counterexample: [0]")
case("a fault-injection failure refuses the commit, and the evidence names the failing case",
     cfg(**{"harness.faultInjection.command": f"{tk.FAKE_CMD} junit reports/fault-injection/junit.xml 2 1 0 --rc 1"}),
     1, overall="FAIL", text="law breaks 0")
case("lint above the baseline refuses the commit, and the evidence lists the new (file, rule) pairs",
     cfg(**{"harness.lint.enabled": "true", "harness.lint.command": f"{tk.FAKE_CMD} lintfail --rc 1"}), 1,
     overall="FAIL", text="src/b.ts: eqeqeq")
case("FAIL outranks BLOCKED in the overall verdict",
     cfg(**{"harness.mutation.changedCommand": f"{tk.FAKE_CMD} mutation 4 6", "harness.property.command": ""}), 1,
     overall="FAIL")

# ── could not measure: BLOCKED, never PASS ───────────────────────────────────────────────────────────
case("a code commit with no qa.config.yaml is BLOCKED", None, 2, overall="BLOCKED", text="harness init")
case("a missing command is BLOCKED", cfg(**{"harness.property.command": ""}), 2, overall="BLOCKED",
     text="no harness.property.command")
case("zero mutants is BLOCKED, not 100%",
     cfg(**{"harness.mutation.changedCommand": f"{tk.FAKE_CMD} mutation 0 0"}), 2, overall="BLOCKED",
     text="zero valid mutants")
case("no mutation tooling in the staged tree is BLOCKED", tk.full, 2, overall="BLOCKED", text="unobtainable",
     tooling=False)


def commit_stale_report(root: Path) -> None:
    # A report COMMITTED to the repository: checked out into the snapshot it would look freshly written.
    tk.put(root, "reports/mutation/mutation.json",
           json.dumps({"files": {"src/a.ts": {"mutants": [{"status": "Killed"}]}}}))
    tk.git(root, "add", "-f", "reports/mutation/mutation.json", check=True)
    tk.git(root, "commit", "-q", "-m", "stale report", check=True)
    stage_source(root)


case("a stale report committed to the repo is never read as this run's result",
     cfg(**{"harness.mutation.changedCommand": f"{tk.FAKE_CMD} none"}), 2, change=commit_stale_report,
     overall="BLOCKED", text="no report at")

# ── the trigger: source vs tests ─────────────────────────────────────────────────────────────────────
case("a TEST-ONLY commit triggers a run and uses the full (test-only) mutation command", tk.full, 0,
     change=lambda r: tk.stage(r, "src/a.test.ts", "// stronger\n"), overall="PASS", trigger="code-change",
     text="test-only change",
     after=lambda r, rec, _o: None if mark(r, "testonly.txt") and mark(r, "changed.txt") is None
     and rec["changedFiles"] == ["src/a.test.ts"] else "the wrong mutation command ran")
case("a source + test commit mutates only the changed source", tk.full, 0, overall="PASS",
     change=lambda r: (stage_source(r), tk.stage(r, "src/a.test.ts", "// t\n"), tk.stage(r, "src/b.ts", "export const b = 1;\n")),
     after=lambda r, rec, _o: None if mark(r, "changed.txt") == "src/a.ts,src/b.ts" else f"got {mark(r, 'changed.txt')!r}")

# ── the bypass is recorded, and is not a pass ────────────────────────────────────────────────────────
case("HARNESS_SKIP=1 on a code change is recorded as forced-skip / SKIPPED, never PASS", tk.full, 0,
     overall="SKIPPED", trigger="forced-skip", text="recorded bypass", env={"HARNESS_SKIP": "1"},
     after=lambda r, rec, _o: None if rec["controls"] == [] and rec["changedFiles"] == ["src/a.ts"]
     and mark(r, "changed.txt") is None else "a control ran, or the changed files were not recorded")


# ── the snapshot is the STAGED content, not the working tree ─────────────────────────────────────────
def staged_differs_from_disk(root: Path) -> None:
    tk.stage(root, "src/a.ts", "STAGED\n")
    tk.put(root, "src/a.ts", "WORKING TREE, NOT STAGED\n")
    tk.put(root, "src/never-staged.ts", "export const x = 1;\n")


def saw_staged(root: Path, rec: dict, _out: str) -> str | None:
    if mark(root, "seen.txt") != "STAGED":
        return f"the control ran on {mark(root, 'seen.txt')!r}, not the staged content"
    if rec["changedFiles"] != ["src/a.ts"]:
        return f"an unstaged file was counted: {rec['changedFiles']}"
    if (root / "src" / "a.ts").read_text(encoding="utf-8") != "WORKING TREE, NOT STAGED\n":
        return "the working tree was modified"
    return None


case("controls run on the STAGED content, not the working tree, and leave the working tree alone",
     lambda r: tk.full(r, **{"harness.property.command":
                              f'{tk.FAKE_CMD} copy src/a.ts "{tk.marks(r).as_posix()}/seen.txt" && {tk.GOOD_PROP}'}),
     0, change=staged_differs_from_disk, overall="PASS", after=saw_staged)


def with_untracked_deps(root: Path) -> None:
    tk.put(root, "node_modules/dep/index.js", "module.exports = 1;\n")
    tk.put(root, "local.cfg", "LOCAL\n")
    stage_source(root)


def deps_survive(root: Path, _rec: dict, _out: str) -> str | None:
    if mark(root, "dep.txt") != "module.exports = 1;":
        return "the linked node_modules was not visible in the snapshot"
    if mark(root, "cfg.txt") != "LOCAL":
        return "the untracked support file was not copied into the snapshot"
    if not (root / "node_modules" / "dep" / "index.js").is_file():
        return "DELETING THE SNAPSHOT DELETED THE REAL node_modules"
    return None


case("untracked dependencies are linked and support files copied in — and the real ones survive cleanup",
     lambda r: tk.full(r, **{
         "harness.mutation.supportFiles": "local.cfg",
         "harness.property.command": f'{tk.FAKE_CMD} copy node_modules/dep/index.js "{tk.marks(r).as_posix()}/dep.txt" && '
                                     f'{tk.FAKE_CMD} copy local.cfg "{tk.marks(r).as_posix()}/cfg.txt" && {tk.GOOD_PROP}'}),
     0, change=with_untracked_deps, overall="PASS", after=deps_survive)


# ── the real lint ratchet, through the snapshot ──────────────────────────────────────────────────────
FAKE_ESLINT = r'''
const fs = require("fs"), path = require("path");
const out = [];
(function walk(d) {
  for (const e of fs.readdirSync(d, { withFileTypes: true })) {
    if (e.name === "node_modules" || e.name.startsWith(".")) continue;
    const p = path.join(d, e.name);
    if (e.isDirectory()) walk(p);
    else if (p.endsWith(".ts")) {
      const n = (fs.readFileSync(p, "utf8").match(/LINT_ERROR/g) || []).length;
      out.push({ filePath: p, messages: Array.from({ length: n }, () => ({ severity: 2, ruleId: "no-undef" })) });
    }
  }
})(process.cwd());
process.stdout.write(JSON.stringify(out));
process.exit(out.some(r => r.messages.length) ? 1 : 0);
'''
LINT_CMD = f'{tk.PY} "$HARNESS_HOME/tools/harness/lint_ratchet.py" -- .'


def lint_repo(baseline: dict, new_source: str):
    def change(root: Path) -> None:
        tk.put(root, "node_modules/eslint/bin/eslint.js", FAKE_ESLINT)
        tk.put(root, "qa-lint-baseline.json", json.dumps(baseline))
        tk.git(root, "add", "qa-lint-baseline.json", check=True)
        tk.git(root, "commit", "-q", "-m", "baseline", check=True)
        tk.stage(root, "src/a.ts", new_source)
    return change


LINT_CFG = cfg(**{"harness.lint.enabled": "true", "harness.lint.command": LINT_CMD})
if shutil.which("node"):
    case("the REAL lint ratchet: a new error above the tracked baseline refuses the commit", LINT_CFG, 1,
         change=lint_repo({"src/a.ts": {"no-undef": 1}}, "LINT_ERROR LINT_ERROR\n"), overall="FAIL",
         text="src/a.ts: no-undef — 2 error(s), baseline allows 1")
    case("the REAL lint ratchet: errors at the baseline pass", LINT_CFG, 0,
         change=lint_repo({"src/a.ts": {"no-undef": 1}}, "LINT_ERROR\n"), overall="PASS",
         text="none above the baseline")
    case("the REAL lint ratchet: no baseline in the staged tree is BLOCKED, not a pass",
         cfg(**{"harness.lint.enabled": "true", "harness.lint.command": LINT_CMD,
                "harness.lint.baseline": "missing-baseline.json"}), 2,
         change=lint_repo({}, "LINT_ERROR\n"), overall="BLOCKED", text="no baseline at")
else:
    results.add("the REAL lint ratchet through the snapshot (3 cases)", None, "node is not installed")


# ── CI mode and the first commit ─────────────────────────────────────────────────────────────────────
def committed_on_a_branch(root: Path) -> None:
    stage_source(root)
    tk.git(root, "commit", "-q", "--no-verify", "-m", "change", check=True)


case("with nothing staged, a plain check of an already-committed change is SKIPPED ...", tk.full, 0,
     change=committed_on_a_branch, overall="SKIPPED")
case("... but --base <ref> (CI) judges everything since the merge-base", tk.full, 0, change=committed_on_a_branch,
     overall="PASS", trigger="code-change", args=("--base", "base"),
     after=lambda r, rec, _o: None if rec["changedFiles"] == ["src/a.ts"] and "merge-base" in rec["gitBase"]
     else f"changedFiles {rec['changedFiles']}, gitBase {rec['gitBase']}")
case("--base with a ref that does not exist is BLOCKED, never 'nothing changed'", tk.full, 2,
     change=committed_on_a_branch, overall="BLOCKED", text="no merge-base", args=("--base", "origin/nope"))


def first_commit() -> None:
    root = tk.sandbox(tk.full, commit=False)
    try:
        tk.git(root, "add", "-A", check=True)
        rc, _out = check(root)
        rec = record(root)
        ok = rc == 0 and rec["overall"] == "PASS" and "src/a.ts" in rec["changedFiles"]
        results.add("the first commit of a repository (no HEAD) is judged, not skipped", ok,
                    f"exit {rc}, overall {rec['overall']}, files {rec['changedFiles']}")
    finally:
        tk.cleanup(root)


first_commit()


# ── through a real `git commit` and the real hook ────────────────────────────────────────────────────
def commits(root: Path) -> int:
    return int(tk.git(root, "rev-list", "--count", "HEAD").stdout.strip())


def commit(root: Path, *args: str, **extra: str) -> tuple[int, str]:
    r = tk.git(root, "-c", f"core.hooksPath={HOOKS}", "commit", "-m", "try", *args, env=tk.env_for(root, **extra))
    return r.returncode, r.stdout + r.stderr


def hook_case(name: str, config, change, expect_commit: bool, *, args: tuple[str, ...] = (), after=None,
              **extra: str) -> None:
    root = tk.sandbox(config)
    try:
        change(root)
        before = commits(root)
        rc, out = commit(root, *args, **extra)
        made = commits(root) == before + 1
        ok = made == expect_commit and (rc == 0) == expect_commit
        detail = f"git exit {rc}, commit {'made' if made else 'refused'}"
        if not ok:
            detail += f": {out[-300:]}"
        if ok and after:
            why = after(root, out)
            if why:
                ok, detail = False, why
        results.add(name, ok, detail)
    finally:
        tk.cleanup(root)


FAILING = cfg(**{"harness.mutation.changedCommand": f"{tk.FAKE_CMD} mutation 4 6"})


def evidence_not_committed(root: Path, _out: str) -> str | None:
    shown = tk.git(root, "show", "--name-only", "--format=", "HEAD").stdout.split()
    if any(f.startswith(EV) for f in shown):
        return f"evidence was committed: {shown}"
    return None if (root / EV / "latest.md").is_file() else "no evidence was written"


hook_case("git commit: a passing code change is committed, and the evidence is not in the commit",
          tk.full, stage_source, True, after=evidence_not_committed)
hook_case("git commit: a surviving mutant refuses the commit",
          FAILING, stage_source, False,
          after=lambda r, out: None if "Commit refused" in out else "the refusal did not explain itself")
hook_case("git commit: a BLOCKED control refuses the commit too",
          cfg(**{"harness.property.command": ""}), stage_source, False)
hook_case("git commit: a docs-only commit goes through even when the code controls would fail",
          FAILING, lambda r: tk.stage(r, "README.md", "# edited\n"), True)
hook_case("git commit -a: an UNSTAGED edit committed with -a is still judged (and refused)",
          FAILING, lambda r: tk.put(r, "src/a.ts", "export const a = 3;\n"), False, args=("-a",))
hook_case("git commit: HARNESS_SKIP=1 lets a code commit through, recorded as a forced skip",
          FAILING, stage_source, True, HARNESS_SKIP="1",
          after=lambda r, _o: None if "forced-skip" in (r / EV / "latest.md").read_text(encoding="utf-8")
          else "the skip was not recorded")


# ── harness evidence ─────────────────────────────────────────────────────────────────────────────────
def evidence_command() -> None:
    root = tk.sandbox(tk.full)
    try:
        rc0, _ = tk.run_script(root, "evidence.py")
        stage_source(root)
        tree = tree_of(root)
        check(root)
        rc1, out1 = tk.run_script(root, "evidence.py")
        rc2, _ = tk.run_script(root, "evidence.py", "--commit", tree)
        staged = tk.git(root, "diff", "--cached", "--name-only").stdout.split()
        ok = (rc0 == 2 and rc1 == 0 and "Overall: **PASS**" in out1 and rc2 == 0
              and f"{EV}/{tree}.json" in staged and f"{EV}/{tree}.md" in staged)
        results.add("harness evidence: shows the latest record; --commit stages one only when asked", ok,
                    f"before any run exit {rc0}, show exit {rc1}, --commit exit {rc2}, staged {len(staged)} file(s)")
    finally:
        tk.cleanup(root)


evidence_command()

sys.exit(results.finish("pre-commit harness fault injection", "The harness"))
