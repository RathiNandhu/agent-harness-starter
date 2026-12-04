#!/usr/bin/env python3
"""Fault injection for `harness compare` (compare.py): Claude Code's record vs a second model, per criterion.

Run: python3 tools/harness/test_compare.py
Exit 0 = every case behaved as specified. Exit 1 = compare does not do what it claims.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import testkit as tk  # noqa: E402

results = tk.Results()
FOLDER = "e2e/tests/ai/t-1"


def setup(claude: dict[str, str], plan_acs=("AC1", "AC2")) -> Path:
    root = tk.sandbox(tk.full)
    tk.put(root, f"{FOLDER}/plan.md", "# plan\n## Acceptance criteria\n" + "".join(f"- {a}: text {a}\n" for a in plan_acs))
    rec = {"schemaVersion": "2.0", "kind": "pr-record", "ticket": "T-1", "testedTree": "x",
           "aiTest": {"overall": "PASS", "by": "Claude Code", "testFolder": FOLDER,
                      "acs": [{"ac": a, "verdict": v} for a, v in claude.items()]}, "overall": "PASS"}
    tk.put(root, "qa-results/T-1.json", json.dumps(rec))
    tk.git(root, "add", "-A", check=True)
    tk.git(root, "commit", "-q", "-m", "record", check=True)
    return root


def second(root: Path, acs: dict[str, str], provider: str = "bedrock", model: str = "some-other-model") -> str:
    p = root / "marks" / "second.json"
    p.parent.mkdir(exist_ok=True)
    p.write_text(json.dumps({"provider": provider, "model": model,
                             "acs": [{"ac": a, "verdict": v} for a, v in acs.items()]}), encoding="utf-8")
    return p.as_posix()


def case(name, claude, theirs, expect_rc, needle, *args, provider="bedrock", model="some-other-model", plan=("AC1", "AC2")):
    root = None
    try:
        root = setup(claude, plan)
        path = second(root, theirs, provider, model) if theirs is not None else (root / "marks/none.json").as_posix()
        rc, out = tk.run_script(root, "compare.py", "--ticket", "T-1", "--second", path, *args)
        ok = rc == expect_rc and needle in out
        results.add(name, ok, f"exit {rc}" + ("" if ok else f" (wanted {expect_rc} and '{needle}'); {out.strip()[-400:]}"))
    finally:
        if root is not None:
            tk.cleanup(root)


P, F, B = "PASS", "FAIL", "BLOCKED"
case("both models pass every criterion: PASS", {"AC1": P, "AC2": P}, {"AC1": P, "AC2": P}, 0, "Overall: **PASS**")
case("both fail one criterion: FAIL, confirmed", {"AC1": P, "AC2": F}, {"AC1": P, "AC2": F}, 1, "confirmed")
case("Claude passes, the second model fails: FAIL, models disagree", {"AC1": P, "AC2": P}, {"AC1": P, "AC2": F}, 1,
     "models disagree")
case("Claude fails, the second model passes: FAIL, models disagree", {"AC1": F, "AC2": P}, {"AC1": P, "AC2": P}, 1,
     "models disagree")
case("the second model could not test one: BLOCKED", {"AC1": P, "AC2": P}, {"AC1": P, "AC2": B}, 2,
     "could not test")
case("the second model answered other criteria: BLOCKED", {"AC1": P, "AC2": P}, {"AC1": P, "AC3": P}, 2,
     "not the plan's")
case("the record's criteria differ from the committed plan: BLOCKED", {"AC1": P}, {"AC1": P, "AC2": P}, 2,
     "differ from the plan")
case("no second-model result, warn mode: SKIPPED (not a pass)", {"AC1": P, "AC2": P}, None, 0, "SKIPPED is not a pass")
case("no second-model result, enforce mode: BLOCKED", {"AC1": P, "AC2": P}, None, 2, "did not run", "--mode", "enforce")
case("the second result is the scripted stand-in: BLOCKED, never counted", {"AC1": P, "AC2": P}, {"AC1": P, "AC2": P},
     2, "STAND-IN", provider="scripted")
case("stand-in allowed for a wiring proof: compared, and labelled as not a real check", {"AC1": P, "AC2": P},
     {"AC1": P, "AC2": P}, 0, "not a check of the code", "--allow-stand-in", provider="scripted")
case("stand-in allowed but enforce mode: never a pass", {"AC1": P, "AC2": P}, {"AC1": P, "AC2": P}, 2,
     "STAND-IN", "--allow-stand-in", "--mode", "enforce", provider="scripted")
case("a 'second model' that is Claude: BLOCKED", {"AC1": P, "AC2": P}, {"AC1": P, "AC2": P}, 2,
     "different model than Claude", provider="anthropic", model="claude-opus-5-5")

def blocked_second(mode_args, expect_rc, label):
    root = None
    try:
        root = setup({"AC1": P, "AC2": P})
        path = root / "marks" / "second.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"provider": "", "model": "", "overall": "BLOCKED", "acs": [],
                                    "reason": "no second model is configured"}), encoding="utf-8")
        rc, out = tk.run_script(root, "compare.py", "--ticket", "T-1", "--second", path.as_posix(), *mode_args)
        ok = rc == expect_rc and "no second model is configured" in out and "different model" not in out
        results.add(label, ok, f"exit {rc}" + ("" if ok else f"; {out.strip()[-300:]}"))
    finally:
        if root is not None:
            tk.cleanup(root)


blocked_second((), 0, "the second model was not configured, warn mode: SKIPPED, with its real reason")
blocked_second(("--mode", "enforce"), 2, "the second model was not configured, enforce mode: BLOCKED, with its real reason")

sys.exit(results.finish("compare fault injection", "compare"))
