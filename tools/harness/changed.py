#!/usr/bin/env python3
"""What the commit changes: the staged file list, the code/test filter, and the input digest.

THE STAGED INDEX, NOT THE WORKING TREE. A commit contains what is staged. A check that reads the
working tree can pass on an edit that was never staged, or miss one that was. Everything here asks git
about the index: `git diff --cached` for the file list and `git write-tree` for the id of the exact
tree the commit will hold.

WHAT COUNTS AS A CODE CHANGE. A staged, non-deleted file with a source extension that is not in a
dependency, build-output or tooling directory — the same rule the mutation preflight uses
(check_mutation_applicability.py), so the two can never disagree about what "code" is. Such a file is
either PRODUCT SOURCE (a mutant can be planted in it) or a TEST. Docs, lockfiles, tool config
(vite.config.ts, .eslintrc.js), stories and type declarations are neither: a commit of only those
changes no code.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gates"))
from check_mutation_applicability import (  # noqa: E402
    SOURCE_EXTENSIONS,
    TEST_PREFIXES,
    TEST_SUFFIXES,
    is_excluded,
)

# Not code under test: Storybook stories and type declarations hold no logic a test could verify.
NOT_CODE_SUFFIXES = (
    ".stories.ts", ".stories.tsx", ".stories.js", ".stories.jsx", ".d.ts",
    # Dart code generators' output (json_serializable, freezed, mockito): written by a tool, not a person.
    ".g.dart", ".freezed.dart", ".mocks.dart",
)


def git(root: Path, *args: str) -> subprocess.CompletedProcess:
    # The caller's environment is kept on purpose: inside a hook git sets GIT_INDEX_FILE, and for
    # `git commit <path>` / `git commit -a` that names a temporary index holding the real commit.
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


def is_tooling_config(name: str) -> bool:
    """A build/lint/test tool's config file: a dotfile, or `<tool>.config.<ext>` / `<tool>.conf.<ext>`."""
    parts = name.split(".")
    return name.startswith(".") or (len(parts) >= 3 and parts[-2] in ("config", "conf"))


def is_test(rel: Path) -> bool:
    return (rel.name.endswith(TEST_SUFFIXES) or rel.name.startswith(TEST_PREFIXES)
            or "__tests__" in rel.parts[:-1])


def classify(paths: list[str]) -> tuple[list[str], list[str]]:
    """(product source, tests) among `paths`. Everything else is not a code change."""
    source: set[str] = set()
    tests: set[str] = set()
    for line in paths:
        if not line.strip():
            continue
        rel = Path(line.strip())
        if rel.suffix not in SOURCE_EXTENSIONS:
            continue
        if any(part.startswith(".") for part in rel.parts[:-1]) or is_excluded(rel):
            continue
        if is_tooling_config(rel.name) or rel.name.endswith(NOT_CODE_SUFFIXES):
            continue
        (tests if is_test(rel) else source).add(rel.as_posix())
    return sorted(source), sorted(tests)


def staged_files(root: Path, base: str | None = None) -> tuple[list[str] | None, str]:
    """Files added, copied, modified or renamed in the index — vs HEAD, or vs the merge-base with
    `base` (CI: the whole pull request). Returns (files, "") or (None, why): a diff that could not be
    read is a could-not-run, never "nothing changed"."""
    against: list[str] = []
    if base:
        mb = git(root, "merge-base", "HEAD", base)
        if mb.returncode != 0:
            return None, f"no merge-base with {base!r} — fetch it, or pass a ref that exists"
        against = [mb.stdout.strip()]
    elif git(root, "rev-parse", "--verify", "--quiet", "HEAD").returncode != 0:
        # First commit of a repository: there is no HEAD to diff against, so every staged file is new.
        ls = git(root, "ls-files", "--cached", "-z")
        if ls.returncode != 0:
            return None, f"git ls-files failed: {ls.stderr.strip()[:160]}"
        return [f for f in ls.stdout.split("\0") if f], ""
    diff = git(root, "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z", *against)
    if diff.returncode != 0:
        return None, f"git diff --cached failed: {diff.stderr.strip()[:160]}"
    return [f for f in diff.stdout.split("\0") if f], ""


def input_digest(root: Path) -> tuple[str | None, str]:
    """`git write-tree`: the id of the exact tree the commit will contain. (tree, "") or (None, why)."""
    wt = git(root, "write-tree")
    if wt.returncode != 0:
        return None, f"git write-tree failed (unmerged paths in the index?): {wt.stderr.strip()[:160]}"
    return wt.stdout.strip(), ""


def head(root: Path) -> str:
    r = git(root, "rev-parse", "--verify", "--quiet", "HEAD")
    return r.stdout.strip() if r.returncode == 0 else "none (first commit)"


def clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """The environment for a configured command. git's hook variables are removed: a tool that runs git
    inside the snapshot must not be pointed back at the real repository's index."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_PREFIX")}
    # A Python tool writing to a pipe on Windows uses the legacy code page unless told otherwise, and
    # its em dashes then arrive as garbage in the log this harness reads back.
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.update(extra or {})
    return env


def staged_deletions(root: Path) -> int:
    """How many files the index deletes. Used only to word the reason for a skip."""
    r = git(root, "diff", "--cached", "--name-only", "--diff-filter=D", "-z")
    return len([f for f in r.stdout.split("\0") if f]) if r.returncode == 0 else 0


def tree_without(root: Path, rev: str, paths: list[str]) -> str | None:
    """The tree of `rev` (a commit or tree) with `paths` removed, without touching the real index."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        env = {k: v for k, v in os.environ.items() if k not in ("GIT_INDEX_FILE",)}
        env["GIT_INDEX_FILE"] = str(Path(tmp) / "index")
        run = lambda *a: subprocess.run(["git", *a], cwd=root, capture_output=True, text=True, env=env)  # noqa: E731
        if run("read-tree", rev).returncode != 0:
            return None
        if paths and run("rm", "-q", "--cached", "--ignore-unmatch", "--", *paths).returncode != 0:
            return None
        out = run("write-tree")
        return out.stdout.strip() if out.returncode == 0 else None
