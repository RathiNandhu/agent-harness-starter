#!/usr/bin/env python3
"""Evidence: one record per commit attempt, written to qa-evidence/ and left UNTRACKED.

    qa-evidence/<tree>.json    the record (schema below)
    qa-evidence/<tree>.md      the same thing as a table a person can read
    qa-evidence/latest.md      a copy of the most recent .md
    qa-evidence/logs/<tree>/   one log per control, plus a copy of each report it read

<tree> is `git write-tree` for the staged index: the id of the exact tree the commit will contain. Two
attempts at the same staged content share a name, and the later one replaces the earlier.

EVERY ATTEMPT WRITES A RECORD — including a skip. "No code change" and "forced skip" are recorded with
overall SKIPPED, never PASS: a control that did not run measured nothing.

UNTRACKED, ON PURPOSE. The hook never `git add`s evidence, and the folder ignores itself (it holds its
own .gitignore), so it does not clutter `git status` and needs no edit to the project's .gitignore. The
cost is stated plainly: evidence is NOT in git history and can be deleted. CI uploads this folder as an
artifact; that is the durable copy.

    evidence.py                  print qa-evidence/latest.md
    evidence.py <tree>           print that record
    evidence.py --commit <tree>  stage that record's .json and .md (`git add -f`) for a developer who
                                 deliberately wants it in a commit. Off by default; nothing calls it.

RECORD
    schemaVersion  "1.0"
    inputDigest    "git-tree:<tree>" — git's own id for the staged tree (SHA-1, or SHA-256 in a
                   sha256 repository; the prefix names what the value is, not a hash algorithm)
    trigger        code-change | no-code-change | forced-skip
    changedFiles   the staged source and test files that triggered the run
    generatedAt    UTC, ISO 8601
    gitBase        the commit the staged tree is compared with (HEAD, or the merge-base in CI)
    controls       [{name, verdict, metric, detail, evidencePath}]
    overall        PASS | FAIL | BLOCKED | SKIPPED
    reason         one line: why it was skipped or could not start (empty otherwise)
    logs           paths of the control logs, relative to the project root
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gates"))
from harness import CANNOT_RUN, VERIFIED, repo_root  # noqa: E402

EVIDENCE_DIR = "qa-evidence"
SCHEMA_VERSION = "1.0"


def folder(project_root: Path) -> Path:
    """qa-evidence/, created on first use with a .gitignore that ignores the whole folder."""
    d = project_root / EVIDENCE_DIR
    d.mkdir(parents=True, exist_ok=True)
    ignore = d / ".gitignore"
    if not ignore.exists():
        ignore.write_text("# Harness evidence is untracked on purpose. CI uploads it as an artifact.\n*\n",
                          encoding="utf-8")
    return d


def logs_dir(project_root: Path, tree: str) -> Path:
    d = folder(project_root) / "logs" / tree
    d.mkdir(parents=True, exist_ok=True)
    return d


def record(tree: str, trigger: str, changed_files: list[str], git_base: str, controls: list[dict],
           overall: str, reason: str = "", logs: list[str] | None = None) -> dict:
    return {
        "schemaVersion": SCHEMA_VERSION,
        "inputDigest": f"git-tree:{tree}",
        "trigger": trigger,
        "changedFiles": changed_files,
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "gitBase": git_base,
        "controls": controls,
        "overall": overall,
        "reason": reason,
        "logs": logs or [],
    }


def render(rec: dict) -> str:
    lines = [
        "# Harness evidence",
        "",
        f"Overall: **{rec['overall']}**",
        "",
        f"- Staged tree: `{rec['inputDigest']}`",
        f"- Trigger: {rec['trigger']}",
        f"- Compared with: `{rec['gitBase']}`",
        f"- Generated: {rec['generatedAt']}",
    ]
    if rec.get("reason"):
        lines.append(f"- Reason: {rec['reason']}")
    files = rec.get("changedFiles") or []
    if files:
        shown = ", ".join(f"`{f}`" for f in files[:20]) + (f", +{len(files) - 20} more" if len(files) > 20 else "")
        lines.append(f"- Changed code ({len(files)}): {shown}")
    lines.append("")
    if rec["controls"]:
        lines += ["| Control | Verdict | Metric | Detail |", "|---|---|---|---|"]
        for c in rec["controls"]:
            verdict = c["verdict"] if c["verdict"] == "PASS" else f"**{c['verdict']}**"
            lines.append(f"| {c['name']} | {verdict} | {c['metric']} | {c['detail'].replace('|', '/')} |")
        lines.append("")
    if rec["overall"] == "SKIPPED":
        lines.append("SKIPPED is not a pass: no control ran, so nothing was measured for this tree.")
    else:
        lines.append("BLOCKED is not a pass: it means a control reached no verdict. Fix what it names and re-run.")
    if rec["overall"] == "PASS":
        lines.append("")
        lines.append("PASS means the staged tree met the configured controls — not that the change is what was asked for.")
    return "\n".join(lines) + "\n"


def write(project_root: Path, rec: dict) -> tuple[Path, Path]:
    """Write <tree>.json, <tree>.md and latest.md. Never stages anything."""
    d = folder(project_root)
    tree = rec["inputDigest"].split(":", 1)[1]
    json_path, md_path = d / f"{tree}.json", d / f"{tree}.md"
    json_path.write_text(json.dumps(rec, indent=2) + "\n", encoding="utf-8")
    md = render(rec)
    md_path.write_text(md, encoding="utf-8")
    (d / "latest.md").write_text(md, encoding="utf-8")
    return json_path, md_path


def main(argv: list[str]) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    root = repo_root()
    d = root / EVIDENCE_DIR
    if argv[:1] == ["--commit"]:
        if len(argv) != 2:
            print("usage: harness evidence --commit <tree>", file=sys.stderr)
            return CANNOT_RUN
        paths = [d / f"{argv[1]}.json", d / f"{argv[1]}.md"]
        if not all(p.is_file() for p in paths):
            print(f"harness evidence: no record for tree {argv[1]} in {d.as_posix()}", file=sys.stderr)
            return CANNOT_RUN
        git = shutil.which("git") or "git"
        r = subprocess.run([git, "add", "-f", "--", *[str(p) for p in paths]], cwd=root)
        if r.returncode != 0:
            return CANNOT_RUN
        print(f"staged {EVIDENCE_DIR}/{argv[1]}.json and .md — they will be in your next commit.")
        return VERIFIED
    if len(argv) > 1:
        print("usage: harness evidence [<tree> | --commit <tree>]", file=sys.stderr)
        return CANNOT_RUN
    target = d / (f"{argv[0]}.md" if argv else "latest.md")
    if not target.is_file():
        print(f"harness evidence: {target.as_posix()} does not exist — no run has written it yet.", file=sys.stderr)
        return CANNOT_RUN
    print(target.read_text(encoding="utf-8"))
    return VERIFIED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
