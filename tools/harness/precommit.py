#!/usr/bin/env python3
"""The pre-commit check: if the commit changes code, test that exact code; otherwise skip and say so.

    1. digest      `git write-tree` — the id of the exact tree being committed
    2. trigger     staged source or test files?            no → SKIPPED evidence, exit 0
    3. snapshot    the STAGED tree, checked out into a temporary folder (`git checkout-index`)
    4. controls    mutation · property-based · fault injection · lint (optional), run in the snapshot
    5. evidence    qa-evidence/<tree>.json + .md, untracked, written before this script exits
    6. exit        0 allow · 1 a control FAILED · 2 a control (or this script) could not reach a verdict

WHY A SNAPSHOT OF THE INDEX AND NOT THE WORKING TREE. A commit contains what is staged. Run the tests
in the working tree and they judge whatever is on disk — including edits that were never staged, and
missing ones that were. The evidence would then describe code that is not the commit. `git
checkout-index` writes the staged files to a folder without creating a commit or a worktree, so every
control runs on exactly the content the commit will hold.

WHAT THE SNAPSHOT SHARES WITH THE CHECKOUT. Dependencies are not in the index, so each folder named in
`harness.snapshot.link` (default: node_modules) is LINKED into the snapshot, and each untracked file in
`harness.mutation.supportFiles` / `harness.snapshot.copy` (a local tool config, a .env) is copied in
when the staged tree does not already hold it. Staged content always wins.

BYPASSES, both recorded and neither a pass:
    HARNESS_SKIP=1        explicit skip (a merge or rebase commit). Evidence says `forced-skip`.
    git commit --no-verify   skips the hook entirely; nothing is written. Only CI plus branch protection
                          enforce — a hook is a convenience on your machine, not a control.

USAGE
    precommit.py                 judge the staged index against HEAD (what the hook runs)
    precommit.py --base <ref>    judge everything changed since the merge-base with <ref> (CI: a pull
                                 request). The tree tested is still the index, which in CI equals HEAD.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
KIT = HERE.parents[1]
sys.path.insert(0, str(HERE.parent / "gates"))
sys.path.insert(0, str(HERE))
from harness import repo_root  # noqa: E402
import changed  # noqa: E402
import config  # noqa: E402
import evidence  # noqa: E402
import run_test_depth as engine  # noqa: E402

FILE_ATTRIBUTE_REPARSE_POINT = 0x400


# ── snapshot ─────────────────────────────────────────────────────────────────────────────────────────
def is_link(path: Path) -> bool:
    """A symlink or a Windows junction — anything whose target must never be walked into."""
    if os.path.islink(path):
        return True
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None and isjunction(path):
        return True
    try:
        return bool(getattr(os.lstat(path), "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT)
    except OSError:
        return False


def safe_rmtree(path: Path) -> None:
    """Delete a directory WITHOUT following links. The snapshot's node_modules is a junction/symlink to
    the real checkout's node_modules: following it would delete the real dependencies."""
    if not os.path.lexists(path):
        return
    if is_link(path):
        try:
            os.rmdir(path)  # removes a junction (or directory symlink) itself, never its target
        except OSError:
            os.unlink(path)
        return
    if os.path.isdir(path):
        for entry in os.scandir(path):
            safe_rmtree(Path(entry.path))
        os.chmod(path, stat.S_IRWXU)
        os.rmdir(path)
    else:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        os.unlink(path)


def link_dir(link: Path, target: Path) -> bool:
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        # A junction needs no elevated rights, unlike a Windows symlink.
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, text=True)
        return r.returncode == 0
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except OSError:
        return False


def names(value: str) -> list[str]:
    return [s.strip() for s in value.split(",") if s.strip()]


def make_snapshot(root: Path) -> tuple[Path | None, str]:
    """The staged tree, checked out into a new temporary folder. (path, "") or (None, why)."""
    snap = Path(tempfile.mkdtemp(prefix="hs-"))
    r = changed.git(root, "checkout-index", "-a", "-f", f"--prefix={snap.as_posix()}/")
    if r.returncode != 0:
        safe_rmtree(snap)
        return None, f"could not check out the staged tree: {r.stderr.strip()[:200]}"
    return snap, ""


def share_with_snapshot(root: Path, snap: Path, cfg: dict) -> str:
    """Link dependency folders and copy untracked support files. Returns "" or why it failed."""
    for name in names(cfg.get("harness.snapshot.link", "")):
        target, link = root / name, snap / name
        if not target.is_dir() or os.path.lexists(link):
            continue  # nothing to link, or the staged tree holds it: staged content wins
        if not link_dir(link, target):
            return f"could not link {name} into the snapshot"
    for name in names(cfg.get("harness.mutation.supportFiles", "")) + names(cfg.get("harness.snapshot.copy", "")):
        src, dest = root / name, snap / name
        if src.is_file() and not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
    return ""


# ── the check ────────────────────────────────────────────────────────────────────────────────────────
def finish(root: Path, rec: dict) -> int:
    json_path, md_path = evidence.write(root, rec)
    overall = rec["overall"]
    out = sys.stdout if overall in ("PASS", "SKIPPED") else sys.stderr
    print(evidence.render(rec), file=out)
    print(f"harness: {overall} — evidence: {md_path.relative_to(root).as_posix()}", file=out)
    if overall in ("FAIL", "BLOCKED"):
        print(
            "\nCommit refused. Fix the code or the tests — do not weaken a control to get past this, and do\n"
            "not reach for --no-verify to make a real failure go away.",
            file=sys.stderr,
        )
    return engine.exit_code(overall)


def ai_on_commit(root: Path) -> tuple[dict, dict]:
    """Run `harness ai-test --hook`. (one more control row, the ai-test result or {})."""
    row = {"name": "ai-test", "verdict": "BLOCKED", "metric": "", "detail": "", "evidencePath": ""}
    if os.environ.get("HARNESS_AI_SKIP", "").strip() == "1":
        row.update(verdict="SKIPPED", detail="HARNESS_AI_SKIP=1 was set: the AI ticket test did not run. Not a pass.")
        return row, {}
    started = time.time() - 1
    print("harness: script controls passed — AI ticket test (Claude Code + Playwright agents)", flush=True)
    # `git commit -a` / `git commit <paths>` build a temporary index: the AI step must read the same one
    # to see what this commit contains, but must not hand it to the tools it runs (clean_env drops it).
    hook_index = os.environ.get("GIT_INDEX_FILE", "")
    rc = subprocess.run([sys.executable, str(KIT / "tools" / "harness" / "ai_test.py"), "--hook"], cwd=root,
                        env=changed.clean_env({"HARNESS_HOOK_INDEX": hook_index} if hook_index else None)).returncode
    runs = [p for p in (root / evidence.EVIDENCE_DIR / "ai-test").glob("*/*/result.json") if p.stat().st_mtime >= started]
    if not runs:
        row["detail"] = f"ai-test exit {rc} and left no result (no ticket id in the branch, or it could not start)"
        return row, {}
    latest = max(runs, key=lambda p: p.stat().st_mtime)
    res = json.loads(latest.read_text(encoding="utf-8"))
    acs = res.get("acs", [])
    row.update(verdict={"PASS": "PASS", "FAIL": "FAIL"}.get(res.get("overall"), "BLOCKED"),
               metric=f"{sum(1 for a in acs if a['verdict'] == 'PASS')}/{len(acs)} acceptance criteria passed" if acs else "",
               detail=res.get("reason") or "; ".join(res.get("problems", [])[:2]),
               evidencePath=latest.parent.relative_to(root).as_posix() + "/report.md")
    return row, res


RESULTS_DIR = "qa-results"


def record_for_pr(root: Path, tree: str, controls: list[dict], res: dict) -> str:
    """Write qa-results/<TICKET>.json and stage it INTO THIS COMMIT. Only inside the real hook
    (HARNESS_IN_HOOK=1, set by .githooks/pre-commit): a manual `harness check` never stages anything.

    The record names the staged tree as it was when the hook started (`testedTree`); the commit adds
    only this file on top. It holds verdicts and the list of criteria and test files — no criterion
    text, no notes, no screenshots — because it travels with the code. Returns a note for the log."""
    ticket = res.get("ticket", "")
    rel = f"{RESULTS_DIR}/{ticket}.json"
    # The code that was tested, without any earlier copy of this record (a second commit for the same
    # ticket carries the previous one in its tree).
    tested = changed.tree_without(root, tree, [rel]) or tree
    rec = {"schemaVersion": "2.0", "kind": "pr-record", "ticket": ticket, "testedTree": tested,
           "recordedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "harnessCheck": {"overall": "PASS", "controls": [{"name": c["name"], "verdict": c["verdict"],
                                                             "metric": c.get("metric", "")} for c in controls]},
           "aiTest": {"overall": res.get("overall"), "by": "Claude Code + Playwright test agents",
                      "testFolder": res.get("testFolder", ""), "specFiles": res.get("specFiles", []),
                      "acs": [{"ac": a["ac"], "verdict": a["verdict"]} for a in res.get("acs", [])]},
           "overall": "PASS"}
    path = root / RESULTS_DIR / f"{ticket}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(rec, indent=2) + "\n", encoding="utf-8", newline="\n")
    # changed.git keeps GIT_INDEX_FILE, so `git commit -a` / `git commit <paths>` (a temporary index)
    # get the record too, not just .git/index.
    added = changed.git(root, "add", "--", path.relative_to(root).as_posix())
    if added.returncode != 0:
        return f"the result record could not be staged: {added.stderr.strip()[:200]}"
    return f"result record {RESULTS_DIR}/{ticket}.json added to this commit"


def main(argv: list[str]) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    base = None
    if argv[:1] == ["--base"] and len(argv) == 2:
        base = argv[1]
    elif argv:
        print("usage: precommit.py [--base <ref>]", file=sys.stderr)
        return engine.exit_code("BLOCKED")

    root = repo_root()
    git_base = changed.head(root)
    tree, why = changed.input_digest(root)
    if tree is None:
        return finish(root, evidence.record("unknown", "code-change", [], git_base, [], "BLOCKED", why))

    files, why = changed.staged_files(root, base)
    if files is None:
        return finish(root, evidence.record(tree, "code-change", [], git_base, [], "BLOCKED", why))
    if base:
        git_base = f"merge-base with {base}"
    source, tests = changed.classify(files)
    code = source + tests

    if not code:
        deleted = changed.staged_deletions(root)
        if files:
            reason = (f"{len(files)} staged file(s), none of them product source or tests "
                      "(docs, config or lockfiles only)")
        elif deleted:
            reason = f"deletions only ({deleted} file(s) removed) — nothing is left in this change to test"
        else:
            reason = "nothing is staged"
        return finish(root, evidence.record(tree, "no-code-change", [], git_base, [], "SKIPPED", reason))

    if os.environ.get("HARNESS_SKIP", "").strip() == "1":
        return finish(root, evidence.record(
            tree, "forced-skip", code, git_base, [], "SKIPPED",
            "HARNESS_SKIP=1 was set — code changed and NO control ran. This is a recorded bypass, not a pass."))

    snap, why = make_snapshot(root)
    if snap is None:
        return finish(root, evidence.record(tree, "code-change", code, git_base, [], "BLOCKED", why))
    try:
        # The staged qa.config.yaml is the one being committed, so it wins. A project that keeps its
        # config untracked still works: fall back to the checkout's copy.
        cfg_path = next((p for p in (snap / config.CONFIG_NAME, root / config.CONFIG_NAME) if p.is_file()), None)
        if cfg_path is None:
            return finish(root, evidence.record(
                tree, "code-change", code, git_base, [], "BLOCKED",
                f"code changed and there is no {config.CONFIG_NAME} — run `harness init` and fill it in"))
        cfg = config.load(cfg_path)
        why = share_with_snapshot(root, snap, cfg)
        if why:
            return finish(root, evidence.record(tree, "code-change", code, git_base, [], "BLOCKED", why))

        env = changed.clean_env({
            "HARNESS_HOME": KIT.as_posix(), "QA_HOME": KIT.as_posix(),
            "HARNESS_PROJECT_ROOT": snap.as_posix(), "QA_PROJECT_ROOT": snap.as_posix(),
            "HARNESS_LINT_BASELINE": (snap / cfg["harness.lint.baseline"]).as_posix(),
        })
        out_dir = evidence.logs_dir(root, tree)
        for old in out_dir.iterdir():  # a re-run of the same tree replaces its logs, never mixes them
            if old.is_file():
                old.unlink()
        run = engine.Run(cfg, snap, out_dir, root, env=env, clean_reports=True)
        controls = engine.run_controls(run, source, tests)
    finally:
        safe_rmtree(snap)

    overall = engine.worst([c["verdict"] for c in controls])
    # The AI ticket test runs only after every script control passed, and only where the project
    # switched it on (harness.aiTest.onCommit). It tests the working folder, not the snapshot, because
    # the app is built and the new tests are written there.
    if overall == "PASS" and cfg.get("harness.aiTest.onCommit", "false").lower() == "true":
        row, res = ai_on_commit(root)
        controls.append(row)
        overall = engine.worst([c["verdict"] for c in controls if c["verdict"] != "SKIPPED"])
        if overall == "PASS" and row["verdict"] == "PASS" and os.environ.get("HARNESS_IN_HOOK") == "1":
            print("harness: " + record_for_pr(root, tree, controls, res), flush=True)
    logs = sorted(run.rel(p) for p in out_dir.glob("*.log"))
    return finish(root, evidence.record(tree, "code-change", code, git_base, controls, overall, logs=logs))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
