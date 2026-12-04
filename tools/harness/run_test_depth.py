#!/usr/bin/env python3
"""The engine: mutation, property-based and fault-injection testing (plus the optional lint control).

WHY THESE THREE. When one agent writes both the code and its tests, a green suite proves little: if it
misread the requirement, both are wrong in the same direction. These controls ask a harder question —
can the tests tell right code from wrong code?

    mutation         plant small bugs in the code; a suite that lets them survive is not testing what
                     it appears to test. Measures VERIFICATION, where coverage only measures execution.
    property-based   state a law the code must obey and let a generator hunt for a counterexample.
    fault injection  make a dependency fail (5xx, timeout, dropped connection) and check the product
                     degrades the way it is supposed to.
    lint (extra)     optional. Fails on lint errors above the recorded baseline.

WHAT THIS KIT DOES AND DOES NOT OWN. It never names a tool. Each control runs the command the project
put in qa.config.yaml and reads back a report in a STANDARD format, so any stack fits:

    mutation         mutation-testing-report-schema JSON (Stryker, PIT via its report plugin, others)
                     — the score is recomputed here from the mutants
    property, fault  JUnit XML — the executed / failed counts are read from the test cases themselves
    lint             the command's exit code: 0 pass, 1 new errors, anything else could-not-run

THE VERDICTS, and the rule underneath them: **a control that did not measure anything is never a pass.**

    PASS     the control ran, measured something, and it met the bar
    FAIL     the control ran and found a defect: score under threshold, a counterexample, a fault the
             product did not survive, a lint error above the baseline
    BLOCKED  no verdict was reached: no command configured, no mutation tooling, no report, a report
             that predates this run, zero tests executed, zero mutants

MUTATION SCOPE follows the change:
    product source changed   `harness.mutation.changedCommand` with {changedFiles} = those files
                             (falls back to the full `command` — a superset — when unset)
    only tests changed       `harness.mutation.testOnlyCommand`, else the full `command`: the source
                             set did not change, so there is no smaller set to mutate

USAGE (the hook calls precommit.py, which snapshots the staged tree and calls run_controls() here):
    run_test_depth.py --mode precommit --staged --out <dir> [--workdir <dir>]
                      [--only mutation,property-based,fault-injection,lint]

Run directly it judges the files staged in the index, running the commands in --workdir (default: the
project root). Writes <dir>/test-depth.json, <dir>/test-depth.md and one <control>.log per control,
then prints VERDICT=<PASS|FAIL|BLOCKED|SKIPPED> and DETAIL=<one line>.

EXIT CODES: harness.py's. 0 every control PASS, or nothing staged changes code (SKIPPED — said so,
never called a pass) · 1 at least one FAIL · 2 nothing worse than BLOCKED but at least one BLOCKED, or
the engine could not start. 2 is not a pass.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "gates"))
sys.path.insert(0, str(HERE))
from harness import CANNOT_RUN, VERIFIED, VIOLATED, repo_root  # noqa: E402
from check_mutation_applicability import mutation_config  # noqa: E402
import changed as changed_mod  # noqa: E402
import config as config_mod  # noqa: E402

ALL_CONTROLS = ("mutation", "property-based", "fault-injection", "lint")

# mutation-testing-report-schema statuses. Detected = the tests noticed the bug; undetected = they did
# not. Compile/runtime errors and ignored/pending mutants say nothing about the tests, so they are left
# out of the score entirely — counting them either way would let a broken build move the number.
DETECTED = {"Killed", "Timeout"}
UNDETECTED = {"Survived", "NoCoverage"}

# Allow a little filesystem clock slack when deciding whether a report was written by THIS run.
FRESHNESS_SLACK_S = 2.0

# SKIPPED ranks below PASS: a control that measured nothing never makes the overall worse, and
# never makes it a pass on its own either (worst() of only SKIPPED is SKIPPED, not PASS).
ORDER = {"FAIL": 3, "BLOCKED": 2, "PASS": 0, "SKIPPED": -1}
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def worst(verdicts: list[str]) -> str:
    return max(verdicts, key=lambda v: ORDER.get(v, 3)) if verdicts else "BLOCKED"


def control(name: str, verdict: str, detail: str, metric: str = "—", evidence: str | None = None) -> dict:
    return {"name": name, "verdict": verdict, "metric": metric, "detail": detail, "evidencePath": evidence}


def find_bash() -> str | None:
    """The bash that configured commands run under, and never Windows' WSL launcher.

    On Windows, CreateProcess searches System32 BEFORE PATH, so a bare "bash" from Python resolves to
    System32's bash.exe, the WSL stub. With no WSL distro installed it stalls ~60 s, prints "Class not
    registered" and exits non-zero, so every control would report a could-not-run that has nothing to
    do with the project. Order: an explicit HARNESS_BASH / QA_BASH, then the first bash.exe on PATH
    that is not under System32 or WindowsApps, then Git for Windows' usual install location.
    """
    explicit = os.environ.get("HARNESS_BASH") or os.environ.get("QA_BASH")
    if explicit and Path(explicit).is_file():
        return explicit
    if os.name != "nt":
        return shutil.which("bash")
    for d in os.environ.get("PATH", "").split(os.pathsep):
        low = d.lower().replace("/", os.sep)
        if not d or f"{os.sep}system32" in low or f"{os.sep}windowsapps" in low:
            continue
        cand = Path(d) / "bash.exe"
        if cand.is_file():
            return str(cand)
    for cand in (Path("C:/Program Files/Git/bin/bash.exe"), Path("C:/Program Files/Git/usr/bin/bash.exe")):
        if cand.is_file():
            return str(cand)
    return None


BASH = find_bash()


class Run:
    """Where one run executes and where its evidence goes."""

    def __init__(self, cfg: dict, workdir: Path, out_dir: Path, project_root: Path,
                 env: dict | None = None, clean_reports: bool = False):
        self.cfg = cfg
        self.workdir = workdir          # where the configured commands run (the staged snapshot)
        self.out_dir = out_dir          # logs and report copies
        self.project_root = project_root  # evidence paths are written relative to this
        self.env = env if env is not None else changed_mod.clean_env()
        # In a snapshot every report must come from this run. A report that was COMMITTED to the
        # repository is checked out moments before the command starts, so its timestamp looks fresh;
        # deleting it first leaves no stale file to be mistaken for a result.
        self.clean_reports = clean_reports
        try:
            self.timeout_min = float(cfg["harness.testDepth.timeoutMinutes"])
        except (KeyError, ValueError):
            self.timeout_min = 60.0

    def rel(self, p: Path) -> str:
        try:
            return p.resolve().relative_to(self.project_root.resolve()).as_posix()
        except ValueError:
            return str(p)

    def report_path(self, key: str) -> Path:
        path = self.workdir / self.cfg[key]
        if self.clean_reports and path.is_file():
            path.unlink()
        return path

    def keep(self, report: Path, name: str) -> str:
        """Copy a report out of the (temporary) workdir into the evidence folder; return its path."""
        dest = self.out_dir / f"{name}-report{report.suffix}"
        try:
            if report.resolve() != dest.resolve():
                shutil.copy2(report, dest)
        except OSError:
            return self.rel(report)
        return self.rel(dest)

    def command(self, cmd: str, log_path: Path) -> tuple[int | None, float, str]:
        """Run a configured command in the workdir through bash. Returns (exit code or None on
        timeout/launch failure, start time, note)."""
        started = time.time()
        if not BASH:
            log_path.write_text(f"$ {cmd}\n\nno usable bash found\n", encoding="utf-8")
            return None, started, "no usable bash found (set HARNESS_BASH to the path of Git Bash's bash.exe)"
        try:
            p = subprocess.run(
                [BASH, "-c", cmd], cwd=self.workdir, capture_output=True, text=True, env=self.env,
                encoding="utf-8", errors="replace", timeout=self.timeout_min * 60,
            )
        except subprocess.TimeoutExpired as exc:
            out = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            log_path.write_text(f"$ {cmd}\n\n{out}\n\nTIMED OUT after {self.timeout_min:g} min\n", encoding="utf-8")
            return None, started, f"timed out after {self.timeout_min:g} min"
        except OSError as exc:
            log_path.write_text(f"$ {cmd}\n\ncould not launch: {exc}\n", encoding="utf-8")
            return None, started, f"could not launch bash: {exc}"
        log_path.write_text(f"$ {cmd}\n\n{p.stdout}\n{p.stderr}\n[exit {p.returncode}]\n", encoding="utf-8")
        return p.returncode, started, ""

    def stale(self, path: Path, started: float) -> str | None:
        """None if the report exists and was written by this run; otherwise why it cannot be trusted.

        A report left over from an earlier run is the most dangerous input here: it parses perfectly
        and describes code that is no longer the code under test.
        """
        shown = self.cfg_rel(path)
        if not path.is_file():
            return f"no report at {shown}"
        if path.stat().st_mtime + FRESHNESS_SLACK_S < started:
            return f"{shown} predates this run — it describes an earlier run, not this one"
        return None

    def cfg_rel(self, path: Path) -> str:
        try:
            return path.relative_to(self.workdir).as_posix()
        except ValueError:
            return str(path)


def tail(log_path: Path, n: int = 1) -> str:
    try:
        lines = [l for l in log_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    except OSError:
        return ""
    return " / ".join(lines[-n:])[:160]


# ── mutation ─────────────────────────────────────────────────────────────────────────────────────────
def template_used(cfg: dict[str, str]) -> bool:
    return bool(cfg.get("harness.mutation.changedCommand", ""))


def mutation(run: Run, source: list[str], tests: list[str]) -> dict:
    name = "mutation"
    cfg = run.cfg
    log = run.out_dir / "mutation.log"
    try:
        threshold = float(cfg["harness.mutation.threshold"])
    except ValueError:
        return control(name, "BLOCKED", f"harness.mutation.threshold {cfg['harness.mutation.threshold']!r} is not a number")

    full = cfg.get("harness.mutation.command", "")
    if source:
        template = cfg.get("harness.mutation.changedCommand", "")
        if template:
            cmd = template.replace("{changedFiles}", ",".join(source))
            scope_note = f"{len(source)} changed file(s)"
        else:
            cmd, scope_note = full, "full — no changedCommand configured"
    else:
        # Only tests changed. The source set is unchanged, so the question is whether the edited tests
        # still catch bugs in ALL of it: there is no smaller set to mutate.
        cmd = cfg.get("harness.mutation.testOnlyCommand", "") or full
        scope_note = f"full — test-only change ({len(tests)} test file(s))"
    if not cmd:
        return control(name, "BLOCKED", "code changed and qa.config.yaml has no harness.mutation.command "
                       "— mutation testing was not run, so the tests' ability to catch a bug is unmeasured")

    # Preflight: is the metric obtainable at all? A command with no tool behind it produces no report,
    # and "no report" is a worse message than "no mutation tool is configured".
    if not mutation_config(run.workdir):
        return control(name, "BLOCKED", "no mutation tooling found in the staged tree (stryker.config.json, "
                       "mutmut.ini, cargo-mutants.toml, a pitest plugin, or a name listed in "
                       "tools/gates/gates.config.json) — the mutation metric is unobtainable")

    report_path = run.report_path("harness.mutation.report")
    rc, started, note = run.command(cmd, log)
    if rc is None:
        return control(name, "BLOCKED", note, evidence=run.rel(log))
    stale = run.stale(report_path, started)
    if stale:
        return control(name, "BLOCKED", f"{stale}; command exited {rc}: {tail(log)}", evidence=run.rel(log))
    kept = run.keep(report_path, name)
    try:
        data = json.loads(report_path.read_text(encoding="utf-8"))
        files = data["files"]
        if not isinstance(files, dict):
            raise TypeError("'files' is not an object")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return control(name, "BLOCKED", f"{run.cfg_rel(report_path)} is not a mutation-testing-report-schema "
                       f"report: {exc}", evidence=kept)

    detected = undetected = 0
    survivors: list[str] = []
    for path, f in files.items():
        for m in (f or {}).get("mutants", []) or []:
            status = m.get("status")
            if status in DETECTED:
                detected += 1
            elif status in UNDETECTED:
                undetected += 1
                line = ((m.get("location") or {}).get("start") or {}).get("line", "?")
                survivors.append(f"{path}:{line} {m.get('mutatorName', '?')} ({status})")
    total = detected + undetected
    if total == 0:
        # A change with nothing to mutate (only template or text, for example) is SKIPPED — but only when
        # the project opted in, the run was scoped to the changed files, the tool exited cleanly, and its
        # own log confirms it found the files and made zero mutants. Anything else is BLOCKED: a mutation
        # run that mutated nothing because of a wrong path or config must never pass quietly.
        pattern = cfg.get("harness.mutation.nothingToMutatePattern", "")
        if pattern and source and template_used(cfg) and rc == 0:
            try:
                confirmed = re.search(pattern, log.read_text(encoding="utf-8", errors="replace"))
            except (OSError, re.error):
                confirmed = None
            if confirmed:
                return control(name, "SKIPPED", f"the changed code has nothing the mutation tool can change "
                               f"({scope_note}; tool: \"{ANSI.sub('', confirmed.group(0)).strip()}\") — not a pass; "
                               "the other controls and the AI ticket test decide", "0 mutants", kept)
        return control(name, "BLOCKED", f"zero valid mutants in the report ({scope_note}) — nothing "
                       "was measured", evidence=kept)
    score = 100.0 * detected / total
    metric = f"{score:.1f}% ({detected}/{total})"
    if score < threshold:
        shown = "; ".join(survivors[:5]) + (f"; +{len(survivors) - 5} more" if len(survivors) > 5 else "")
        return control(name, "FAIL", f"score {score:.1f}% is under the {threshold:g}% threshold "
                       f"({scope_note}). Surviving mutants: {shown}", metric, kept)
    return control(name, "PASS", f"score {score:.1f}% >= {threshold:g}% threshold ({scope_note}); "
                   f"{len(survivors)} survivor(s)", metric, kept)


# ── JUnit-reported suites (property-based, fault injection) ─────────────────────────────────────────
def junit_suite(run: Run, name: str, key: str, what: str) -> dict:
    cfg = run.cfg
    log = run.out_dir / f"{name}.log"
    cmd = cfg.get(f"{key}.command", "")
    if not cmd:
        return control(name, "BLOCKED", f"code changed and qa.config.yaml has no {key}.command — no {what} ran")
    report_path = run.report_path(f"{key}.report")
    rc, started, note = run.command(cmd, log)
    if rc is None:
        return control(name, "BLOCKED", note, evidence=run.rel(log))
    stale = run.stale(report_path, started)
    if stale:
        return control(name, "BLOCKED", f"{stale}; command exited {rc}: {tail(log)}", evidence=run.rel(log))
    kept = run.keep(report_path, name)
    try:
        root = ET.parse(report_path).getroot()
    except (OSError, ET.ParseError) as exc:
        return control(name, "BLOCKED", f"{run.cfg_rel(report_path)} is not readable JUnit XML: {exc}", evidence=kept)

    # CASE PATTERN (optional `<key>.casePattern`, a regex on "<classname> <name>"). Found on a real
    # Playwright run: a suite's login/setup project runs as a dependency and lands in the same JUnit
    # report. When its login timed out, every fault test was skipped and the setup failures were
    # counted as fault-injection FAILURES — a product verdict reached without one fault test running.
    # With a pattern, only matching cases are this control's evidence; a failure elsewhere is setup,
    # and with zero matching cases executed the control is BLOCKED, naming that setup failure.
    pattern_src = cfg.get(f"{key}.casePattern", "")
    try:
        pattern = re.compile(pattern_src) if pattern_src else None
    except re.error as exc:
        return control(name, "BLOCKED", f"{key}.casePattern {pattern_src!r} is not a valid regex: {exc}")

    executed = 0
    failures: list[str] = []
    setup_failures: list[str] = []
    for tc in root.iter("testcase"):
        if tc.find("skipped") is not None:
            continue
        label = f"{tc.get('classname', '')} {tc.get('name', '')}"
        ours = pattern is None or bool(pattern.search(label))
        bad = tc.find("failure")
        if bad is None:
            bad = tc.find("error")
        msg = ""
        if bad is not None:
            msg = (bad.get("message") or (bad.text or "")).strip().replace("\n", " ")
        if not ours:
            if bad is not None:
                setup_failures.append(f"{tc.get('name', '?')}: {msg[:160]}")
            continue
        executed += 1
        if bad is not None:
            failures.append(f"{tc.get('name', '?')}: {msg[:200]}")
    metric = f"{executed - len(failures)}/{executed} passed"
    if executed == 0:
        if setup_failures:
            shown = " | ".join(setup_failures[:2]) + (f" | +{len(setup_failures) - 2} more" if len(setup_failures) > 2 else "")
            return control(name, "BLOCKED", f"zero {what} executed — setup outside them failed first: "
                           f"{shown}", "0 executed", kept)
        return control(name, "BLOCKED", f"zero {what} executed — the report exists but holds no run test "
                       "case, so nothing was measured", "0 executed", kept)
    if failures:
        shown = " | ".join(failures[:3]) + (f" | +{len(failures) - 3} more" if len(failures) > 3 else "")
        return control(name, "FAIL", f"{len(failures)} of {executed} failed: {shown}", metric, kept)
    if rc != 0:
        # Every recorded case passed but the runner still failed: something OUTSIDE the cases broke
        # (setup, a reporter, a worker). Not a defect in the product, and not a pass either.
        return control(name, "BLOCKED", f"every recorded case passed but the command exited {rc} "
                       f"outside any recorded case: {tail(log)}", metric, run.rel(log))
    return control(name, "PASS", f"{executed} {what} executed, all passed", metric, kept)


# ── lint (extra control) ─────────────────────────────────────────────────────────────────────────────
def lint(run: Run) -> dict:
    """The lint ratchet as a control. Judged by exit code — harness.py's contract, which lint_ratchet.py
    follows: 0 nothing above the baseline, 1 new errors, anything else it could not run."""
    name = "lint"
    log = run.out_dir / "lint.log"
    cmd = run.cfg.get("harness.lint.command", "")
    if not cmd:
        return control(name, "BLOCKED", "harness.lint.enabled is true and qa.config.yaml has no harness.lint.command")
    rc, _started, note = run.command(cmd, log)
    if rc is None:
        return control(name, "BLOCKED", note, evidence=run.rel(log))
    try:
        lines = log.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    if rc == 0:
        said = next((l.strip()[len("verified:"):].strip() for l in lines if l.strip().startswith("verified:")), "")
        return control(name, "PASS", said or "lint command exited 0", "0 new errors", run.rel(log))
    if rc == 1:
        # lint_ratchet.py prints one "  - <file>: <rule> — N error(s), baseline allows M" per new pair.
        pairs = [l.strip()[2:].strip() for l in lines if l.startswith("  - ")]
        shown = " | ".join(pairs[:5]) + (f" | +{len(pairs) - 5} more" if len(pairs) > 5 else "")
        return control(name, "FAIL", f"lint errors above the baseline: {shown or tail(log, 3)}",
                       f"{len(pairs)} new (file, rule) pair(s)" if pairs else "exit 1", run.rel(log))
    # harness.report() states the reason on a "note:" line; prefer it over the log's last lines.
    said = next((l.strip()[len("note:"):].strip() for l in lines if l.strip().startswith("note:")), "")
    return control(name, "BLOCKED", f"lint could not run (exit {rc}): {said or tail(log, 2)}", evidence=run.rel(log))


# ── orchestration ────────────────────────────────────────────────────────────────────────────────────
def lint_enabled(cfg: dict) -> bool:
    return cfg.get("harness.lint.enabled", "").strip().lower() in ("true", "yes", "1", "on")


def run_controls(run: Run, source: list[str], tests: list[str], only: list[str] | None = None) -> list[dict]:
    """Run every control (or those in `only`) for a commit that changes `source` and/or `tests`."""
    run.out_dir.mkdir(parents=True, exist_ok=True)
    runners = {
        "mutation": lambda: mutation(run, source, tests),
        "property-based": lambda: junit_suite(run, "property-based", "harness.property", "property tests"),
        "fault-injection": lambda: junit_suite(run, "fault-injection", "harness.faultInjection",
                                               "fault-injection tests"),
        "lint": lambda: lint(run),
    }
    wanted = [n for n in ALL_CONTROLS if only is None or n in only]
    if only is None and not lint_enabled(run.cfg):
        wanted.remove("lint")  # optional: not enabled means not run and not reported — never a pass
    return [runners[n]() for n in wanted]


def render(controls: list[dict], title: str, overall: str) -> str:
    rows = "\n".join(
        f"| {c['name']} | {'**' + c['verdict'] + '**' if c['verdict'] != 'PASS' else 'PASS'} | {c['metric']} "
        f"| {c['detail'].replace('|', '/')} |" for c in controls
    )
    return (
        f"# {title}\n\n"
        f"Overall: **{overall}**\n\n"
        "| Control | Verdict | Metric | Detail |\n|---|---|---|---|\n"
        f"{rows}\n\n"
        "BLOCKED is not a pass: it means the control reached no verdict. Fix what it names and re-run.\n"
    )


def exit_code(overall: str) -> int:
    return {"PASS": VERIFIED, "SKIPPED": VERIFIED, "FAIL": VIOLATED}.get(overall, CANNOT_RUN)


def main(argv: list[str]) -> int:
    # Windows consoles default to a legacy code page; never let an em dash in a detail crash the run.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    def bad(why: str) -> int:
        print(f"run_test_depth: {why}", file=sys.stderr)
        print("usage: run_test_depth.py --mode precommit --staged --out <dir> [--workdir <dir>] "
              f"[--only {','.join(ALL_CONTROLS)}]", file=sys.stderr)
        print(f"VERDICT=BLOCKED\nDETAIL=test depth could not start: {why}")
        return CANNOT_RUN

    opts: dict[str, str] = {}
    staged = False
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--staged":
            staged = True
            i += 1
        elif a in ("--mode", "--out", "--workdir", "--only") and i + 1 < len(argv):
            opts[a] = argv[i + 1]
            i += 2
        else:
            return bad(f"unknown or incomplete argument {a!r}")
    if opts.get("--mode") != "precommit" or not staged or "--out" not in opts:
        return bad("the only mode is `--mode precommit --staged`, and --out is required")
    only = None
    if "--only" in opts:
        only = [c.strip() for c in opts["--only"].split(",") if c.strip()]
        if not only or any(c not in ALL_CONTROLS for c in only):
            return bad(f"--only takes a comma-separated list of: {', '.join(ALL_CONTROLS)}")

    root = repo_root()
    workdir = Path(opts["--workdir"]).resolve() if "--workdir" in opts else root
    out_dir = Path(opts["--out"])
    if not out_dir.is_absolute():
        out_dir = root / out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    files, why = changed_mod.staged_files(root)
    if files is None:
        return bad(why)
    source, tests = changed_mod.classify(files)
    if not source and not tests:
        print("No staged file changes code — no control ran. This is SKIPPED, not a pass.")
        print("VERDICT=SKIPPED\nDETAIL=no code change staged")
        return VERIFIED

    cfg_path = root / config_mod.CONFIG_NAME
    if not cfg_path.is_file():
        return bad(f"{config_mod.CONFIG_NAME} not found in {root.as_posix()} — run `harness init`")
    cfg = config_mod.load(cfg_path)

    controls = run_controls(Run(cfg, workdir, out_dir, root), source, tests, only)
    overall = worst([c["verdict"] for c in controls])
    (out_dir / "test-depth.json").write_text(json.dumps(controls, indent=2) + "\n", encoding="utf-8")
    md = render(controls, f"Test depth — {len(source)} source, {len(tests)} test file(s) staged", overall)
    (out_dir / "test-depth.md").write_text(md, encoding="utf-8")

    print(md)
    print(f"VERDICT={overall}")
    print("DETAIL=" + ", ".join(f"{c['name']} {c['verdict']} ({c['metric']})" for c in controls))
    return exit_code(overall)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
