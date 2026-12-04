#!/usr/bin/env python3
"""harness compare — the developer's Claude Code result vs a second, different model's result, per criterion.

    compare.py --ticket <ID> --second <result.json> [--head <commit>] [--mode warn|enforce] [--allow-stand-in]

Inputs, all read from the commit under test except the second model's result:
  - the record the commit hook added (qa-results/<TICKET>.json): Claude Code's verdict per criterion
  - the committed plan (<testFolder>/plan.md): the list of acceptance criteria both models answered
  - the second model's result.json (written by the pipeline's second-model step): its verdict per criterion

Rule, per acceptance criterion:
    record PASS + second PASS  → PASS
    record FAIL + second FAIL  → FAIL  (confirmed)
    one PASS, the other FAIL   → FAIL  (models disagree — a person reviews)
    either could not test      → BLOCKED
Overall: FAIL if any criterion failed, else BLOCKED if any was blocked, else PASS.

Refused (BLOCKED) instead of compared: no record, a criteria list that differs between the plan, the
record and the second model, and a second model that is the scripted STAND-IN (it is not a model at
all; --allow-stand-in exists only to prove the pipeline wiring and never yields a real pass).
No second-model result at all: SKIPPED with a note in warn mode, BLOCKED in enforce mode.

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

AC_LINE = re.compile(r"^\s*[-*]\s*\**(AC\d+)\**\s*[:.)\-–]\s*(.+?)\s*$", re.M)
TICKET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
STAND_IN = "scripted"


def per_ac(mine: str, theirs: str) -> tuple[str, str]:
    if mine == "PASS" and theirs == "PASS":
        return "PASS", "both models pass"
    if mine == "FAIL" and theirs == "FAIL":
        return "FAIL", "confirmed: both models fail it"
    if {mine, theirs} == {"PASS", "FAIL"}:
        return "FAIL", "models disagree — a person reviews"
    return "BLOCKED", "one model could not test it"


def compare(plan_acs: list[str], record: dict, second: dict) -> tuple[str, list[dict], list[str]]:
    problems: list[str] = []
    mine = {a["ac"]: a["verdict"] for a in (record.get("aiTest") or {}).get("acs", [])}
    theirs = {a["ac"]: a["verdict"] for a in second.get("acs", [])}
    if not plan_acs:
        problems.append("the committed plan lists no acceptance criteria")
    if sorted(mine) != sorted(plan_acs):
        problems.append(f"the record's criteria {sorted(mine)} differ from the plan's {sorted(plan_acs)}")
    if sorted(theirs) != sorted(plan_acs):
        problems.append(f"the second model answered {sorted(theirs)}, not the plan's {sorted(plan_acs)}")
    rows = []
    for ac in plan_acs:
        verdict, why = per_ac(mine.get(ac, "BLOCKED"), theirs.get(ac, "BLOCKED"))
        rows.append({"ac": ac, "claude": mine.get(ac, "—"), "second": theirs.get(ac, "—"), "verdict": verdict, "why": why})
    verdicts = [r["verdict"] for r in rows]
    overall = "FAIL" if "FAIL" in verdicts else "BLOCKED" if (problems or "BLOCKED" in verdicts or not rows) else "PASS"
    return overall, rows, problems


def main(argv: list[str]) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(prog="harness compare")
    ap.add_argument("--ticket", required=True)
    ap.add_argument("--second", required=True, help="the second model's result.json")
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--mode", choices=["warn", "enforce"], default="warn")
    ap.add_argument("--allow-stand-in", action="store_true",
                    help="wiring proof only: compare a stand-in's result, and never call it a real pass")
    args = ap.parse_args(argv)
    if not TICKET_RE.match(args.ticket):
        print(f"harness compare: BLOCKED — '{args.ticket}' is not a usable ticket id", file=sys.stderr)
        return 2
    root = repo_root()
    lines = [f"# Model comparison — {args.ticket}", ""]

    def done(verdict: str, body: list[str], rows: list[dict] | None = None, second: dict | None = None) -> int:
        text = "\n".join(lines + [f"Overall: **{verdict}**", ""] + body + [""])
        folder = evidence.folder(root)
        (folder / "compare.md").write_text(text, encoding="utf-8")
        (folder / "compare.json").write_text(json.dumps({"ticket": args.ticket, "overall": verdict, "rows": rows or [],
                                                         "secondModel": (second or {}).get("model", "")}, indent=2),
                                             encoding="utf-8")
        print(text)
        print(f"harness compare: {verdict}")
        return {"PASS": 0, "SKIPPED": 0, "FAIL": 1}.get(verdict, 2)

    rel = f"qa-results/{args.ticket}.json"
    shown = changed.git(root, "show", f"{args.head}:{rel}")
    if shown.returncode != 0:
        return done("BLOCKED", [f"- no record: {rel} is not in the commit under test"])
    record = json.loads(shown.stdout)
    folder = (record.get("aiTest") or {}).get("testFolder", "")
    plan = changed.git(root, "show", f"{args.head}:{folder}/plan.md") if folder else None
    plan_acs = list(dict.fromkeys(a.upper() for a, _ in AC_LINE.findall(plan.stdout))) if plan and plan.returncode == 0 else []

    second_path = Path(args.second)
    if not second_path.is_file():
        note = f"- no second-model result at {args.second}: the second model did not run"
        return done("SKIPPED" if args.mode == "warn" else "BLOCKED",
                    [note, "- SKIPPED is not a pass: only one model has judged this change."])
    try:
        second = json.loads(second_path.read_text(encoding="utf-8"))
    except ValueError:
        return done("BLOCKED", [f"- the second model's result is not valid JSON: {args.second}"])
    if not second.get("acs"):
        # The second model ran into a wall before judging anything (no model configured, no plan, the app
        # did not start): say why, and treat it like "did not run".
        why = second.get("reason") or "it produced no verdicts"
        return done("SKIPPED" if args.mode == "warn" else "BLOCKED",
                    [f"- the second model did not judge this change: {why}",
                     "- SKIPPED is not a pass: only one model has judged this change."], second=second)
    provider = str(second.get("provider", ""))
    if provider == STAND_IN and not args.allow_stand_in:
        return done("BLOCKED", ["- the second result came from the scripted STAND-IN, not a model. Configure a "
                                "real second model; a stand-in never counts."], second=second)
    if provider in ("", "claude", "anthropic") or "claude" in str(second.get("model", "")).lower():
        return done("BLOCKED", ["- the second result must come from a different model than Claude"], second=second)

    overall, rows, problems = compare(plan_acs, record, second)
    body = [f"- First model: {(record.get('aiTest') or {}).get('by', 'Claude Code')} (developer's machine, record {rel})",
            f"- Second model: {second.get('model', '?')} via {provider} (pipeline)", "",
            "| Criterion | Claude Code | Second model | Result | Why |", "|---|---|---|---|---|"]
    body += [f"| {r['ac']} | {r['claude']} | {r['second']} | {r['verdict']} | {r['why']} |" for r in rows]
    body += [""] + [f"- {p}" for p in problems]
    if provider == STAND_IN:
        body += ["", "**STAND-IN:** the second result came from the scripted stand-in. This proves the pipeline "
                 "wiring only; it is not a check of the code."]
        overall = "BLOCKED" if overall == "PASS" and args.mode == "enforce" else overall
    return done(overall, body, rows, second)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
