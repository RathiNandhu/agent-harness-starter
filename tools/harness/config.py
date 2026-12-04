#!/usr/bin/env python3
"""qa.config.yaml: the flat `key: value` parser, the defaults, and the required-key check.

WHY FLAT TEXT AND NO YAML LIBRARY. Every script in this kit is Python standard library only: a check
that needs `pip install` has a way to fail that has nothing to do with the property it checks. One
`dotted.key: value` per line needs no library to read.

WHAT IS REQUIRED. Nothing is required for a commit that changes no code — the harness skips before it
reads a single key. For a commit that does change code, each control needs its own command; a control
whose command is missing is reported BLOCKED by the engine, by name. `missing_required` names those
keys for `harness where` and for the check below.

Run directly to check a project's file:  python3 tools/harness/config.py
EXIT CODES: harness.py's. 0 every required key present · 1 a required key is missing or a key is
malformed · 2 there is no qa.config.yaml to read. 2 is not a pass.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gates"))
from harness import CANNOT_RUN, VERIFIED, VIOLATED, repo_root, report  # noqa: E402

CONFIG_NAME = "qa.config.yaml"

DEFAULTS = {
    "harness.mutation.report": "reports/mutation/mutation.json",
    "harness.mutation.threshold": "60",
    "harness.property.report": "reports/property/junit.xml",
    "harness.faultInjection.report": "reports/fault-injection/junit.xml",
    "harness.lint.enabled": "false",
    "harness.lint.baseline": "qa-lint-baseline.json",
    "harness.snapshot.link": "node_modules",
    "harness.testDepth.timeoutMinutes": "60",
    # `harness ai-test` only. None of these is read by `harness check`.
    "harness.aiTest.allowedHosts": "localhost,127.0.0.1",
    "harness.aiTest.playwrightDir": ".",
    "harness.aiTest.model": "claude-opus-5-5",
    "harness.aiTest.effort": "medium",
    "harness.aiTest.fallbacks": "default",
    "harness.aiTest.maxScenarios": "6",
    "harness.aiTest.maxSteps": "30",
    "harness.aiTest.actionTimeoutMs": "8000",
    "harness.aiTest.timeoutMinutes": "30",
    "harness.aiTest.startTimeoutSeconds": "120",
    "harness.aiTest.relativeUrls": "true",
}

# One command per control. Mutation is satisfied by either form: the engine falls back from
# `changedCommand` to `command` (see run_test_depth.mutation).
REQUIRED_ANY = [
    ("harness.mutation.command", "harness.mutation.changedCommand"),
    ("harness.property.command",),
    ("harness.faultInjection.command",),
]


def parse_flat_yaml(text: str) -> dict[str, str]:
    """One `key: value` per line. Blank lines and `#` comment lines are skipped."""
    cfg: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        value = value.strip()
        # A value quoted as a whole ("@fault") means the text inside the quotes.
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'" and value.count(value[0]) == 2:
            value = value[1:-1]
        cfg[key.strip()] = value
    return cfg


def load(path: Path) -> dict[str, str]:
    """The file's values over DEFAULTS. An empty value keeps the default."""
    cfg = dict(DEFAULTS)
    cfg.update({k: v for k, v in parse_flat_yaml(path.read_text(encoding="utf-8")).items() if v})
    return cfg


def missing_required(cfg: dict[str, str]) -> list[str]:
    return [" or ".join(group) for group in REQUIRED_ANY if not any(cfg.get(k) for k in group)]


def main() -> int:
    path = repo_root() / CONFIG_NAME
    if not path.is_file():
        return report(CONFIG_NAME, CANNOT_RUN, violations=[
            f"{path.as_posix()} does not exist. Run `harness init` to create it from the example."])
    try:
        cfg = load(path)
    except (OSError, UnicodeDecodeError) as exc:
        return report(CONFIG_NAME, CANNOT_RUN, violations=[f"{CONFIG_NAME} could not be read: {exc}"])
    malformed = [k for k in cfg if " " in k or k.endswith(".")]
    if malformed:
        return report(CONFIG_NAME, VIOLATED, violations=[
            f"malformed key(s): {malformed}. Keys are flat dotted paths like 'harness.mutation.command'."])
    missing = missing_required(cfg)
    if missing:
        return report(CONFIG_NAME, VIOLATED, violations=[
            f"missing or empty: {missing}. A code commit would be BLOCKED on each of these controls."])
    return report(CONFIG_NAME, VERIFIED,
                  verified=["a command is configured for mutation, property and fault injection"])


if __name__ == "__main__":
    sys.exit(main())
