#!/usr/bin/env python3
"""The developer's result for a pull request, recorded on their machine and checked by the pipeline.

    harness pr-record <TICKET-ID> --base <ref> [--ticket-file <path>] [--headed]
        on the developer's machine, before raising the pull request:
          1. refuses if any product source or test file is modified or staged (the tests must run on
             exactly the code that is committed)
          2. harness check --base <ref>          script controls; if they do not pass, it stops here
          3. harness ai-test <TICKET> --base <ref>   Claude in a real browser; the harness judges
          4. writes qa-results/<TICKET>.json and .md, to be committed with the saved tests

    harness pr-verify --ticket <TICKET-ID> [--head <commit>] [--base <ref>]
        in the pipeline: no build, no model, no secrets. Reads the record from the commit under test and
        checks that it is bound to this code and that both parts passed.

WHAT THE RECORD PROVES, AND WHAT IT DOES NOT. It names the exact commit the tests ran on, and the
pipeline refuses it when the branch's own commits since then changed anything but the record and the
saved tests — so a stale record is caught. It is still SELF-REPORTED: someone who edits the file can
forge it. The checks the pipeline makes for itself are the replay of the saved tests and, later, the
second model's run.

THE RECORD HOLDS no screenshots, page outlines, logs or ticket text (QA pages can show patient data):
only verdicts, scenario titles, saved-test paths, the model and the commit. The full evidence stays in
qa-evidence/ on the developer's machine.

EXIT CODES: 0 PASS (or SKIPPED: no code) · 1 FAIL · 2 BLOCKED, or the record is missing or stale.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "gates"))
from harness import repo_root  # noqa: E402
import changed  # noqa: E402
import config  # noqa: E402
import evidence  # noqa: E402

RESULTS_DIR = "qa-results"
OK = ("PASS", "SKIPPED")


def say(msg: str) -> None:
    print(msg, flush=True)


def worst(*verdicts: str) -> str:
    """FAIL > BLOCKED > PASS > SKIPPED. Anything unknown counts as BLOCKED."""
    v = [x for x in verdicts if x]
    if not v:
        return "BLOCKED"
    if "FAIL" in v:
        return "FAIL"
    if any(x not in OK for x in v):
        return "BLOCKED"
    return "PASS" if "PASS" in v else "SKIPPED"


def code(verdict: str) -> int:
    return {"PASS": 0, "SKIPPED": 0, "FAIL": 1}.get(verdict, 2)


def spec_prefix(root: Path) -> str:
    """Where ai-test saves its tests, relative to the project root, ending in '/'."""
    cfg_path = root / config.CONFIG_NAME
    cfg = config.load(cfg_path) if cfg_path.is_file() else dict(config.DEFAULTS)
    pw = cfg.get("harness.aiTest.playwrightDir", ".")
    spec = cfg.get("harness.aiTest.specDir", "") or f"{pw.rstrip('/')}/tests/ai"
    return Path(spec).as_posix().lstrip("./").rstrip("/") + "/"


# ── record ───────────────────────────────────────────────────────────────────────────────────────────
def dirty_code(root: Path) -> list[str]:
    """Product source or test files that are modified or staged but not committed."""
    p = changed.git(root, "status", "--porcelain=v1", "-z", "--untracked-files=no")
    entries = [e for e in p.stdout.split("\0") if e]
    paths = [e[3:] for e in entries if len(e) > 3]
    source, tests = changed.classify(paths)
    return source + tests


def latest_ai_result(root: Path, ticket: str, since: float) -> dict | None:
    runs = sorted((evidence.folder(root) / "ai-test" / ticket).glob("*/result.json"))
    fresh = [r for r in runs if r.stat().st_mtime >= since]
    return json.loads(fresh[-1].read_text(encoding="utf-8")) if fresh else None


def render(rec: dict) -> str:
    ai = rec["aiTest"]
    out = [f"# Pull-request record — {rec['ticket']}", "", f"Overall: **{rec['overall']}**", "",
           f"- Tested commit: `{rec['commit']}`",
           f"- Compared with: {rec['base']} (merge-base `{rec['mergeBase'][:12]}`)",
           f"- Recorded: {rec['recordedAt']}", "",
           "| Part | Verdict | Detail |", "|---|---|---|",
           f"| Script controls (`harness check`) | {rec['harnessCheck']['overall']} | "
           + "; ".join(f"{c['name']} {c['verdict']}" + (f" ({c['metric']})" if c.get('metric') else "")
                       for c in rec["harnessCheck"]["controls"]) + " |",
           f"| AI ticket test (`harness ai-test`, {ai.get('model') or '—'}) | {ai['overall']} | "
           + (f"{sum(1 for s in ai['scenarios'] if s['verdict'] == 'PASS')} of {len(ai['scenarios'])} scenarios passed"
              if ai["scenarios"] else ai.get("reason", "")) + " |", ""]
    if ai["scenarios"]:
        out += ["| Scenario | Verdict |", "|---|---|"]
        out += [f"| {s['id']}: {s['title']} | {s['verdict']} |" for s in ai["scenarios"]] + [""]
    if ai["savedTests"]:
        out += ["Saved tests (commit them with this record):", ""] + [f"- `{t}`" for t in ai["savedTests"]] + [""]
    out += ["The full evidence (screenshots, logs, reports) stays in `qa-evidence/` on the machine that ran it.",
            "This record is checked by the pipeline (`harness pr-verify`): it must name a commit of this",
            "branch, and nothing but the record and the saved tests may change after it.", ""]
    return "\n".join(out)


def record(args: argparse.Namespace) -> int:
    root = repo_root()
    head = changed.git(root, "rev-parse", "HEAD")
    if head.returncode != 0:
        return blocked("this repository has no commits yet")
    head_sha = head.stdout.strip()
    dirty = dirty_code(root)
    if dirty:
        return blocked("these code files have uncommitted changes, and the tests must run on exactly the committed "
                       "code: " + ", ".join(dirty[:8]) + (" …" if len(dirty) > 8 else "") + ". Commit or stash them first.")
    mb = changed.git(root, "merge-base", "HEAD", args.base)
    if mb.returncode != 0:
        return blocked(f"no merge-base with {args.base!r} — fetch it first (git fetch origin)")

    started = datetime.now(timezone.utc).timestamp() - 1
    say(f"harness pr-record: 1/2 script controls (harness check --base {args.base})")
    rc = subprocess.run([sys.executable, str(HERE / "precommit.py"), "--base", args.base], cwd=root).returncode
    tree = changed.git(root, "rev-parse", "HEAD^{tree}").stdout.strip()
    ev = evidence.folder(root) / f"{tree}.json"
    if ev.is_file() and ev.stat().st_mtime >= started:
        check = json.loads(ev.read_text(encoding="utf-8"))
    else:
        check = {"overall": "BLOCKED", "controls": [], "reason": f"harness check exit {rc} and wrote no fresh evidence"}
    if check.get("trigger") == "forced-skip":
        # HARNESS_SKIP=1 means code changed and nothing ran. A pull request is never recorded on that.
        check["overall"], check["reason"] = "BLOCKED", "HARNESS_SKIP=1 was set, so no script control ran"
    check_part = {"overall": check["overall"], "trigger": check.get("trigger", ""), "reason": check.get("reason", ""),
                  "controls": [{"name": c["name"], "verdict": c["verdict"], "metric": c.get("metric", "")}
                               for c in check.get("controls", [])]}

    ai_part = {"overall": "SKIPPED", "model": "", "scenarios": [], "savedTests": [], "usage": {},
               "reason": "not run: the script controls did not pass"}
    if check_part["overall"] in OK:
        say(f"harness pr-record: 2/2 AI ticket test (harness ai-test {args.ticket} --base {args.base})")
        cmd = [sys.executable, str(HERE / "ai_test.py"), args.ticket, "--base", args.base, "--skip-without-code"]
        if args.ticket_file:
            cmd += ["--ticket-file", args.ticket_file]
        if args.headed:
            cmd.append("--headed")
        subprocess.run(cmd, cwd=root)
        ai = latest_ai_result(root, args.ticket, started)
        if ai is None:
            ai_part.update(overall="BLOCKED", reason="harness ai-test left no result")
        else:
            # NEW-TESTS (written, not yet reviewed) is not OK: only reviewed tests count.
            ai_part = {"overall": ai.get("overall", "BLOCKED"), "model": "Claude Code + Playwright test agents",
                       "scenarios": [{"id": a["ac"], "title": a["text"], "verdict": a["verdict"]}
                                     for a in ai.get("acs", [])],
                       "savedTests": ai.get("specFiles", []) if ai.get("overall") != "NEW-TESTS" else [],
                       "usage": ai.get("seconds", {}), "reason": ai.get("reason", "")}

    rec = {"schemaVersion": "1.0", "kind": "pr-record", "ticket": args.ticket, "commit": head_sha,
           "base": args.base, "mergeBase": mb.stdout.strip(),
           "recordedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "harnessCheck": check_part, "aiTest": ai_part,
           "overall": worst(check_part["overall"], ai_part["overall"])}
    out = root / RESULTS_DIR
    out.mkdir(exist_ok=True)
    (out / f"{args.ticket}.json").write_text(json.dumps(rec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (out / f"{args.ticket}.md").write_text(render(rec), encoding="utf-8")
    say("\n" + render(rec))
    files = [f"{RESULTS_DIR}/{args.ticket}.json", f"{RESULTS_DIR}/{args.ticket}.md", *ai_part["savedTests"]]
    if rec["overall"] in OK:
        say("harness pr-record: " + rec["overall"] + ". Review the saved tests, then commit the record with them:\n"
            "  git add " + " ".join(f'"{f}"' for f in files) + "\n"
            f'  git commit -m "{args.ticket}: harness and AI test record"')
    else:
        say(f"harness pr-record: {rec['overall']} — fix what failed and run pr-record again. "
            "A record that is not PASS will be refused by the pipeline.")
    return code(rec["overall"])


def blocked(reason: str) -> int:
    print(f"harness pr-record: BLOCKED — {reason}\nNo record was written.", file=sys.stderr)
    return 2


# ── verify ───────────────────────────────────────────────────────────────────────────────────────────
def verify(args: argparse.Namespace) -> int:
    root = repo_root()
    problems: list[str] = []
    rel = f"{RESULTS_DIR}/{args.ticket}.json"
    show = changed.git(root, "show", f"{args.head}:{rel}")
    rec: dict = {}
    if show.returncode != 0:
        problems.append(f"no record: {rel} is not in the commit under test. On your machine run "
                        f"`harness pr-record {args.ticket} --base <destination>` and commit the result.")
    else:
        try:
            rec = json.loads(show.stdout)
        except ValueError:
            problems.append(f"{rel} is not valid JSON")

    verdict = "BLOCKED"
    if rec:
        sha = str(rec.get("commit", ""))
        if rec.get("ticket") != args.ticket:
            problems.append(f"the record is for {rec.get('ticket')!r}, not {args.ticket}")
        elif changed.git(root, "cat-file", "-e", f"{sha}^{{commit}}").returncode != 0:
            problems.append(f"the tested commit {sha[:12]} is not in this repository (rebased or never pushed)")
        elif changed.git(root, "merge-base", "--is-ancestor", sha, args.head).returncode != 0:
            problems.append(f"the tested commit {sha[:12]} is not part of this branch (it was rebased or amended "
                            "after the record was made). Run pr-record again.")
        else:
            # The branch's own commits since the record. Commits that came from the destination branch are
            # left out, so a pipeline that tests a merge of the destination into this branch still works.
            rng = [f"{sha}..{args.head}"] + (["--not", args.base] if args.base else [])
            log = changed.git(root, "log", "--format=", "--name-only", "--no-renames", *rng)
            allowed = (f"{RESULTS_DIR}/", spec_prefix(root))
            touched = sorted({p for p in log.stdout.splitlines() if p.strip()})
            later = [p for p in touched if not p.startswith(allowed)]
            if log.returncode != 0:
                problems.append(f"could not read the commits since {sha[:12]}")
            elif later:
                problems.append("the record is stale: these files changed after the tests ran on "
                                f"{sha[:12]}: " + ", ".join(later[:8]) + (" …" if len(later) > 8 else "")
                                + ". Run pr-record again on the latest commit.")
            for t in (rec.get("aiTest") or {}).get("savedTests", []):
                if changed.git(root, "cat-file", "-e", f"{args.head}:{t}").returncode != 0:
                    problems.append(f"the saved test {t} is listed in the record but not committed")
        verdict = str(rec.get("overall", "BLOCKED"))
        parts = {"script controls": (rec.get("harnessCheck") or {}).get("overall"),
                 "AI ticket test": (rec.get("aiTest") or {}).get("overall")}
        for name, v in parts.items():
            if v not in OK:
                problems.append(f"{name}: {v or 'missing'} in the record")

    overall = "PASS" if not problems else ("FAIL" if verdict == "FAIL" else "BLOCKED")
    if not problems and verdict == "SKIPPED":
        overall = "SKIPPED"
    lines = [f"# Pull-request check — {args.ticket}", "", f"Overall: **{overall}**", ""]
    if rec:
        lines += [f"- Record: `{rel}` — tested commit `{str(rec.get('commit', ''))[:12]}`, recorded {rec.get('recordedAt', '?')}",
                  f"- Script controls: {(rec.get('harnessCheck') or {}).get('overall')}",
                  f"- AI ticket test: {(rec.get('aiTest') or {}).get('overall')} ({(rec.get('aiTest') or {}).get('model') or '—'})", ""]
    lines += [f"- {p}" for p in problems] or ["The record is bound to this branch's code and both parts passed."]
    lines += ["", "The record is self-reported by the machine that ran it. What this pipeline checks for itself: "
              "that the record belongs to this code; the saved tests and the second model are separate steps.", ""]
    text = "\n".join(lines)
    folder = evidence.folder(root)
    (folder / "pr-verify.md").write_text(text, encoding="utf-8")
    say(text)
    say(f"harness pr-verify: {overall}")
    return code(overall)


def main(argv: list[str]) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    if argv[:1] == ["verify"]:
        ap = argparse.ArgumentParser(prog="harness pr-verify")
        ap.add_argument("--ticket", required=True)
        ap.add_argument("--head", default="HEAD", help="the commit under test (CI: the pipeline's commit)")
        ap.add_argument("--base", default="", help="the destination branch, so its own commits are not counted")
        vargs = ap.parse_args(argv[1:])
        if not ai_ticket_ok(vargs.ticket):
            print(f"harness pr-verify: BLOCKED — '{vargs.ticket}' is not a usable ticket id", file=sys.stderr)
            return 2
        return verify(vargs)
    ap = argparse.ArgumentParser(prog="harness pr-record")
    ap.add_argument("ticket")
    ap.add_argument("--base", required=True, help="the branch the pull request will go into, e.g. origin/dev")
    ap.add_argument("--ticket-file")
    ap.add_argument("--headed", action="store_true")
    args = ap.parse_args(argv[1:] if argv[:1] == ["record"] else argv)
    if not ai_ticket_ok(args.ticket):
        return blocked(f"'{args.ticket}' is not a usable ticket id")
    return record(args)


def ai_ticket_ok(ticket: str) -> bool:
    import re
    return bool(re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$", ticket))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
