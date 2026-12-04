#!/usr/bin/env python3
"""Shared fixtures for the harness's own fault-injection suites (test_test_depth.py, test_precommit.py).

**A control nobody has watched fail is a comment.** Each suite builds a throwaway git repository, makes
the situation real (a surviving mutant, a counterexample, a stale report, a docs-only commit), runs the
real scripts, and asserts their EXACT exit code and the words that tell a reader what to do.

The configured "tools" are a tiny fake (tools/fake.py inside the throwaway repository) that writes the
same report formats Stryker and a JUnit reporter write. The engine only ever reads reports, so this
exercises every verdict path without installing a mutation tool.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

KIT = Path(__file__).resolve().parents[2]
# The interpreter running this suite, in a form bash accepts on Windows too.
PY = '"' + Path(sys.executable).as_posix() + '"'
IDENT = ["-c", "user.email=t@example.invalid", "-c", "user.name=t", "-c", "commit.gpgsign=false",
         "-c", "core.autocrlf=false"]

FAKE = r'''
import json, sys, time, pathlib
args = sys.argv[1:]
rc = 0
if "--rc" in args:
    i = args.index("--rc"); rc = int(args[i + 1]); args = args[:i] + args[i + 2:]
kind = args[0]
def write(p, text):
    p = pathlib.Path(p); p.parent.mkdir(parents=True, exist_ok=True); p.write_text(text, encoding="utf-8")
if kind == "mutation":
    killed, survived = int(args[1]), int(args[2])
    mutants = [{"id": str(i), "mutatorName": "EqualityOperator", "status": "Killed",
                "location": {"start": {"line": i + 1, "column": 1}}} for i in range(killed)]
    mutants += [{"id": "s%d" % i, "mutatorName": "ConditionalExpression", "status": "Survived",
                 "location": {"start": {"line": 100 + i, "column": 1}}} for i in range(survived)]
    write("reports/mutation/mutation.json", json.dumps({"schemaVersion": "1", "thresholds": {},
          "files": {"src/a.ts": {"language": "typescript", "source": "", "mutants": mutants}}}))
elif kind == "badjson":
    write("reports/mutation/mutation.json", "{not json")
elif kind == "junit":
    path, passed, failed, skipped = args[1], int(args[2]), int(args[3]), int(args[4])
    cases = ['<testcase name="law holds %d"/>' % i for i in range(passed)]
    cases += ['<testcase name="law breaks %d"><failure message="Property failed after 3 tests. '
              'Counterexample: [0]"/></testcase>' % i for i in range(failed)]
    cases += ['<testcase name="skipped %d"><skipped/></testcase>' % i for i in range(skipped)]
    write(path, '<?xml version="1.0"?><testsuites><testsuite name="s">%s</testsuite></testsuites>' % "".join(cases))
elif kind == "junitsetup":
    # A Playwright-shaped report: a failed login setup case, plus the real cases skipped after it.
    write(args[1], '<?xml version="1.0"?><testsuites><testsuite name="s">'
          '<testcase name="authenticate" classname="auth/auth.setup.ts"><failure message="Test timeout of 60000ms exceeded."/></testcase>'
          '<testcase name="F1 @fault 500 handled" classname="fault/x.spec.ts"><skipped/></testcase>'
          '</testsuite></testsuites>')
elif kind == "junitmixed":
    # Setup passed, a non-matching case failed, the matching @fault case passed.
    write(args[1], '<?xml version="1.0"?><testsuites><testsuite name="s">'
          '<testcase name="authenticate" classname="auth/auth.setup.ts"/>'
          '<testcase name="unrelated" classname="ui/y.spec.ts"><failure message="boom"/></testcase>'
          '<testcase name="F1 @fault 500 handled" classname="fault/x.spec.ts"/>'
          '</testsuite></testsuites>')
elif kind == "record":
    write(args[1], " ".join(args[2:]))
elif kind == "copy":
    write(args[2], pathlib.Path(args[1]).read_text(encoding="utf-8"))
elif kind == "lintfail":
    print("lint_ratchet: VIOLATED\n\n  - src/a.ts: no-undef — 2 error(s), baseline allows 0\n"
          "  - src/b.ts: eqeqeq — 1 error(s), baseline allows 0")
elif kind == "lintok":
    print("lint_ratchet: VERIFIED\n  verified: 3 lint error(s), none above the baseline of 3")
elif kind == "sleep":
    time.sleep(float(args[1]))
sys.exit(rc)
'''

FAKE_CMD = f"{PY} tools/fake.py"
GOOD_MUT = f"{FAKE_CMD} mutation 8 2"   # 80%
GOOD_PROP = f"{FAKE_CMD} junit reports/property/junit.xml 5 0 0"
GOOD_FAULT = f"{FAKE_CMD} junit reports/fault-injection/junit.xml 3 0 0"


# A stand-in for the `claude` command (Claude Code), shared by test_ai_test.py and test_pr_record.py.
FAKE_CLAUDE = r'''
import json, os, re, sys, pathlib
args = sys.argv[1:]
mark = pathlib.Path(os.environ["FAKE_MARKS"])
if args[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": True, "authMethod": os.environ.get("FAKE_AUTH", "claude.ai")}))
    sys.exit(0)
prompt = args[args.index("-p") + 1]
tools = args[args.index("--allowedTools") + 1]
settings = args[args.index("--settings") + 1]
phase = ("plan" if "playwright-test-planner" in prompt else "generate" if "playwright-test-generator" in prompt
         else "run" if "Playwright tests exactly once" in prompt else "other")
with mark.open("a", encoding="utf-8") as m:
    m.write(json.dumps({"phase": phase, "tools": tools, "settings": settings,
                        "apiKey": "ANTHROPIC_API_KEY" in os.environ, "cwd": os.getcwd()}) + "\n")
if phase == "plan":
    path = re.search(r"save it\s+as (\S+)\. Seed", prompt).group(1)
    p = pathlib.Path(path); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(os.environ.get("FAKE_PLAN", "# plan\n## Acceptance criteria\n- AC1: saves\n- AC2: refuses empty\n"), encoding="utf-8")
elif phase == "generate":
    folder = pathlib.Path(re.search(r"Put every test file in (\S+)\.", prompt).group(1))
    for name, titles in json.loads(os.environ.get("FAKE_SPECS", '{"ac1.spec.ts": ["[AC1] saves"], "ac2.spec.ts": ["[AC2] refuses empty"]}')).items():
        body = "".join(f"test({json.dumps(t)}, async () => {{}});\n" for t in titles)
        (folder / name).write_text("import { test } from '../../support/fixture';\n" + body, encoding="utf-8")
elif phase == "run" and not os.environ.get("FAKE_NO_RESULTS"):
    rows = json.loads(os.environ.get("FAKE_RESULTS", '[["[AC1] saves", "ai/t-1/ac1.spec.ts", "passed"], ["[AC2] refuses empty", "ai/t-1/ac2.spec.ts", "passed"]]'))
    suites = [{"title": f, "file": f, "specs": [{"title": t, "file": f, "tests": [{"status": "skipped" if s == "skipped" else "expected",
              "results": [{"status": s, "attachments": []}]}]}]} for t, f, s in rows]
    out = pathlib.Path(os.environ["PLAYWRIGHT_JSON_OUTPUT_NAME"]); out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"suites": suites}), encoding="utf-8")
print(json.dumps({"is_error": False, "result": os.environ.get("FAKE_ANSWER", "done")}))
'''

def git(root: Path, *args: str, env: dict | None = None, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *IDENT, *args], cwd=root, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env, check=check)


def put(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")
    return p


def stage(root: Path, rel: str, text: str) -> None:
    put(root, rel, text)
    git(root, "add", "--", rel, check=True)


def marks(root: Path) -> Path:
    """A folder OUTSIDE any snapshot that a fake command can leave a note in, to prove what it ran on."""
    return root / "marks"


def full(root: Path, **over: str) -> dict[str, str]:
    """A healthy config: every control configured and passing. Each mutation form leaves a different
    mark, so a case can tell which one ran and what it was given."""
    m = marks(root).as_posix()
    cfg = {
        "harness.mutation.command": f'{FAKE_CMD} record "{m}/full.txt" ran && {GOOD_MUT}',
        "harness.mutation.changedCommand": f'{FAKE_CMD} record "{m}/changed.txt" {{changedFiles}} && {GOOD_MUT}',
        "harness.mutation.testOnlyCommand": f'{FAKE_CMD} record "{m}/testonly.txt" ran && {GOOD_MUT}',
        "harness.property.command": GOOD_PROP,
        "harness.faultInjection.command": GOOD_FAULT,
    }
    cfg.update(over)
    return {k: v for k, v in cfg.items() if v}


def sandbox(config=full, *, tooling: bool = True, commit: bool = True) -> Path:
    """A throwaway repository with one base commit: a source file, its test, a doc, the fake tool, a
    mutation-tool config (unless tooling=False) and qa.config.yaml (unless config is None).
    `config` is a dict, or a function of the sandbox path returning one."""
    root = Path(tempfile.mkdtemp(prefix="harness-t-"))
    put(root, "tools/fake.py", FAKE)
    put(root, "src/a.ts", "export const a = 1;\n")
    put(root, "src/a.test.ts", "// test for a\n")
    put(root, "README.md", "# sandbox\n")
    put(root, ".gitignore", "marks/\nnode_modules/\nlocal.cfg\nout/\n")
    if tooling:
        put(root, "stryker.config.json", "{}\n")
    if config is not None:
        cfg = config(root) if callable(config) else config
        put(root, "qa.config.yaml", "".join(f"{k}: {v}\n" for k, v in cfg.items()))
    git(root, "init", "-q", check=True)
    if commit:
        git(root, "add", "-A", check=True)
        git(root, "commit", "-q", "-m", "base", check=True)
        git(root, "branch", "base", check=True)
    return root


def env_for(root: Path, **extra: str) -> dict[str, str]:
    """The standalone layout: the kit stays where it is, QA_PROJECT_ROOT names the project to judge."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_PREFIX", "HARNESS_SKIP",
                        "HARNESS_LINT_BASELINE", "QA_LINT_BASELINE")}
    env.update({"PYTHONDONTWRITEBYTECODE": "1", "QA_PROJECT_ROOT": str(root), "HARNESS_PROJECT_ROOT": str(root),
                "HARNESS_HOME": KIT.as_posix()})
    env.update(extra)
    return env


def run_script(root: Path, script: str, *args: str, **extra_env: str) -> tuple[int, str]:
    p = subprocess.run([sys.executable, str(KIT / "tools" / "harness" / script), *args], cwd=root,
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       env=env_for(root, **extra_env))
    return p.returncode, p.stdout + p.stderr


def cleanup(root: Path) -> None:
    # The harness's own link-safe delete: never follows a junction or symlink out of the sandbox.
    sys.path.insert(0, str(KIT / "tools" / "harness"))
    from precommit import safe_rmtree
    try:
        safe_rmtree(root)
    except OSError:
        pass


class Results:
    def __init__(self) -> None:
        self.rows: list[tuple[str, bool | None, str]] = []

    def add(self, name: str, ok: bool | None, detail: str) -> None:
        self.rows.append((name, ok, detail))

    def finish(self, title: str, subject: str) -> int:
        for s in (sys.stdout, sys.stderr):
            try:
                s.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError):
                pass
        print(f"{title} — every case makes the situation real\n")
        failed = skipped = 0
        for name, ok, detail in self.rows:
            label = "PASS" if ok else "NOT RUN" if ok is None else "FAIL"
            print(f"  [{label}] {name}  ({detail})")
            failed += 1 if ok is False else 0
            skipped += 1 if ok is None else 0
        print()
        if failed:
            print(f"{failed} of {len(self.rows)} case(s) did not behave as specified.", file=sys.stderr)
            print(f"{subject} does not do what it claims. Fix IT, never this suite.", file=sys.stderr)
            return 1
        ran = len(self.rows) - skipped
        if skipped:
            # A case that could not run proved nothing. Say so with a non-zero, non-failure exit.
            print(f"{ran} case(s) behaved as specified; {skipped} could NOT RUN — that is not a pass for them.",
                  file=sys.stderr)
            return 3
        print(f"all {ran} cases behaved as specified — each control fires on a real defect, stays quiet "
              "when it should, and reports BLOCKED rather than passing when it measured nothing.")
        return 0
