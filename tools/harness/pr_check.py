#!/usr/bin/env python3
"""harness pr-verify — the pipeline's check of the developer's result record. No build, model or secrets.

    pr_check.py --ticket <ID> [--head <commit>] [--base <ref>]

The commit hook adds qa-results/<TICKET>.json to the commit when the script controls and the AI ticket
test both passed. This check reads it from the branch and asks:

  1. Does the pull request change code at all?             no  → SKIPPED (nothing to judge)
  2. Is there a record on this branch?                     no  → BLOCKED
  3. Is it this harness's format (schema 2)?               no  → BLOCKED
  4. Is it bound to the code of the commit that added it?  no  → BLOCKED (testedTree differs)
  5. Did any CODE change on the branch after that commit?  yes → BLOCKED (stale: commit again)
  6. Did the record pass, and are its test files here?     no  → FAIL / BLOCKED
Commits that came from the destination branch are never counted, so a pipeline that tests a merge of
the destination into the pull request still works. Non-code commits after the record (docs) are fine:
the hook skips them and writes no new record.

THE RECORD IS SELF-REPORTED. This catches a missing, failing or stale record, not a forged one. The
independent checks are the second model's run and the comparison (compare.py).

EXIT CODES: 0 PASS or SKIPPED · 1 FAIL · 2 BLOCKED.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "gates"))
from harness import repo_root  # noqa: E402
import changed  # noqa: E402
import evidence  # noqa: E402

RESULTS_DIR = "qa-results"
TICKET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def branch_files(root: Path, rng: list[str]) -> list[str]:
    """Files touched by this branch's own commits in the range (destination commits left out)."""
    log = changed.git(root, "log", "--format=", "--name-only", "--no-renames", *rng)
    return sorted({p for p in log.stdout.splitlines() if p.strip()})


def code_in(paths: list[str]) -> list[str]:
    source, tests = changed.classify(paths)
    return source + tests


def check(root: Path, ticket: str, head: str, base: str) -> tuple[str, dict, list[str]]:
    """(verdict, record or {}, reasons)."""
    rel = f"{RESULTS_DIR}/{ticket}.json"
    not_base = ["--not", base] if base else []
    if not code_in(branch_files(root, [head, *not_base])):
        return "SKIPPED", {}, ["this pull request changes no product source or test files"]

    found = changed.git(root, "log", "-1", "--format=%H", head, *not_base, "--", rel)
    commit = found.stdout.strip()
    if not commit:
        return "BLOCKED", {}, [f"no result record: {rel} is not on this branch. Commit with the harness hook on "
                               "(harness.aiTest.onCommit: true), so a passing commit adds it."]
    shown = changed.git(root, "show", f"{commit}:{rel}")
    if shown.returncode != 0:
        return "BLOCKED", {}, [f"the last commit touching {rel} ({commit[:12]}) deleted it — commit again with the hook on"]
    try:
        rec = json.loads(shown.stdout)
    except ValueError:
        return "BLOCKED", {}, [f"{rel} is not valid JSON"]
    if rec.get("schemaVersion") != "2.0" or rec.get("kind") != "pr-record":
        return "BLOCKED", rec, [f"{rel} is not a version-2 record (written by the commit hook) — commit again"]
    if rec.get("ticket") != ticket:
        return "BLOCKED", rec, [f"the record is for {rec.get('ticket')!r}, not {ticket}"]

    reasons: list[str] = []
    actual = changed.tree_without(root, commit, [rel])
    if actual != rec.get("testedTree"):
        reasons.append(f"the record does not match the code of the commit that added it ({commit[:12]}): it was "
                       "edited, or written for other code")
    later = code_in(branch_files(root, [f"{commit}..{head}", *not_base]))
    if later:
        reasons.append("the record is stale: code changed after it was written: " + ", ".join(later[:6])
                       + (" …" if len(later) > 6 else "") + ". Commit again with the hook on.")
    for t in (rec.get("aiTest") or {}).get("specFiles", []):
        if changed.git(root, "cat-file", "-e", f"{head}:{t}").returncode != 0:
            reasons.append(f"the test {t} named in the record is not in this commit")
    parts = {"script controls": (rec.get("harnessCheck") or {}).get("overall"),
             "AI ticket test": (rec.get("aiTest") or {}).get("overall")}
    failed = [f"{k}: {v}" for k, v in parts.items() if v != "PASS"]
    if failed:
        reasons += [f"the record says {f}" for f in failed]
        return ("FAIL" if any("FAIL" in f for f in failed) else "BLOCKED"), rec, reasons
    return ("BLOCKED" if reasons else "PASS"), rec, reasons


def main(argv: list[str]) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(prog="harness pr-verify")
    ap.add_argument("--ticket", required=True)
    ap.add_argument("--head", default="HEAD", help="the commit under test (CI: the pipeline's commit)")
    ap.add_argument("--base", default="", help="the destination branch; its own commits are not counted")
    args = ap.parse_args(argv)
    if not TICKET_RE.match(args.ticket):
        print(f"harness pr-verify: BLOCKED — '{args.ticket}' is not a usable ticket id", file=sys.stderr)
        return 2
    root = repo_root()
    verdict, rec, reasons = check(root, args.ticket, args.head, args.base)
    acs = (rec.get("aiTest") or {}).get("acs", [])
    lines = [f"# Pull-request check — {args.ticket}", "", f"Overall: **{verdict}**", ""]
    if rec:
        lines += [f"- Record: `{RESULTS_DIR}/{args.ticket}.json`, recorded {rec.get('recordedAt', '?')}",
                  f"- Script controls: {(rec.get('harnessCheck') or {}).get('overall')}",
                  f"- AI ticket test ({(rec.get('aiTest') or {}).get('by', '?')}): {(rec.get('aiTest') or {}).get('overall')}"
                  + (" — " + ", ".join(f"{a['ac']} {a['verdict']}" for a in acs) if acs else ""), ""]
    lines += [f"- {r}" for r in reasons] or ["The record belongs to this code and every part passed."]
    lines += ["", "The record is self-reported. This checks it is complete, current and passing; the second "
              "model's run is the independent check.", ""]
    text = "\n".join(lines)
    (evidence.folder(root) / "pr-check.md").write_text(text, encoding="utf-8")
    print(text)
    print(f"harness pr-verify: {verdict}")
    return {"PASS": 0, "SKIPPED": 0, "FAIL": 1}.get(verdict, 2)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
