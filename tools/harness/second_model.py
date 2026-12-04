#!/usr/bin/env python3
"""harness second-model — a second, NON-Claude model tests the same acceptance criteria, in the pipeline.

    second_model.py <TICKET-ID> [--out <result.json>]

Same tools and the same instructions Claude Code used on the developer's machine, a different brain:
  1. the acceptance criteria come from the committed plan (<testFolder>/plan.md lines "- AC1: ...")
  2. Planner  — the model, with Playwright's planner instructions and tools, plans its OWN scenarios
  3. Generator — the model writes its OWN Playwright tests, tagged [ACn], into a separate folder
  4. Run       — the model calls run_tests; this file runs exactly one Playwright command
  5. the verdict per criterion comes from Playwright's own result file (the same judge() as ai-test)
The tools are served by Playwright's own tool server (`npx playwright run-test-mcp-server`, from the
project's .mcp.json); this file speaks MCP to it and a provider-neutral format to the model.

THE MODEL IS PLUGGABLE (harness.secondModel.provider). Built in:
  scripted  a STAND-IN that replays prepared turns (HARNESS_SECOND_SCRIPT). Not a model: its result is
            marked provider "scripted", and compare.py refuses to count it.
Other providers are added as adapters (one class with complete()); until one is configured the step
reports BLOCKED, never a pass. A Claude model is refused: the second model must be a different one.

LIMITS ON THE MODEL. It may navigate only inside the application's own site, write only into the
second-model folder, and run only the one Playwright command. Turns per phase are capped.

EXIT CODES: 0 PASS · 1 FAIL · 2 BLOCKED (including no model configured).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "gates"))
from harness import repo_root  # noqa: E402
import ai_test  # noqa: E402
import changed  # noqa: E402
import config  # noqa: E402
import evidence  # noqa: E402

TOOL_TEXT_LIMIT = 12000


# ── providers (the only model-specific code) ─────────────────────────────────────────────────────────
class Blocked(Exception):
    pass


class Scripted:
    """The stand-in. Replays a JSON list of turns: {"text": "...", "tool_calls": [{"name", "args"}]}."""
    name = "scripted"

    def __init__(self, cfg: dict[str, str]):
        path = os.environ.get("HARNESS_SECOND_SCRIPT") or cfg.get("harness.secondModel.script", "")
        if not path or not Path(path).is_file():
            raise Blocked("the scripted stand-in has no script (HARNESS_SECOND_SCRIPT)")
        self.turns = json.loads(Path(path).read_text(encoding="utf-8"))
        self.i = 0
        self.model = "scripted stand-in"

    def complete(self, system: str, messages: list[dict], tools: list[dict]) -> dict:
        if self.i >= len(self.turns):
            return {"text": "(the stand-in has no more turns)", "tool_calls": []}
        turn = self.turns[self.i]
        self.i += 1
        calls = [{"id": f"c{self.i}-{n}", "name": c["name"], "args": c.get("args", {})}
                 for n, c in enumerate(turn.get("tool_calls", []))]
        return {"text": turn.get("text", ""), "tool_calls": calls}


PROVIDERS = {"scripted": Scripted}


def make_model(cfg: dict[str, str]):
    provider = cfg.get("harness.secondModel.provider", "").strip().lower()
    if not provider:
        raise Blocked("no second model is configured (harness.secondModel.provider). Nothing was tested.")
    if provider in ("claude", "anthropic") or "claude" in cfg.get("harness.secondModel.model", "").lower():
        raise Blocked("the second model must be a different model than Claude")
    if provider not in PROVIDERS:
        raise Blocked(f"the provider '{provider}' has no adapter yet (built in: {', '.join(PROVIDERS)})")
    return PROVIDERS[provider](cfg)


# ── Playwright's tool server, over MCP stdio ─────────────────────────────────────────────────────────
class ToolServer:
    def __init__(self, cmd: list[str], cwd: Path, env: dict[str, str], log: Path):
        self.log = log.open("w", encoding="utf-8")
        self.p = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=self.log, text=True, encoding="utf-8", errors="replace")
        self.next_id = 0
        self.lock = threading.Lock()

    def request(self, method: str, params: dict | None = None, timeout: float = 300) -> dict:
        with self.lock:
            self.next_id += 1
            rid = self.next_id
            self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}) + "\n")
            self.p.stdin.flush()
            end = time.time() + timeout
            while time.time() < end:
                line = self.p.stdout.readline()
                if not line:
                    raise Blocked(f"Playwright's tool server stopped (see {self.log.name})")
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("id") == rid:
                    if "error" in msg:
                        raise RuntimeError(str(msg["error"].get("message", msg["error"]))[:400])
                    return msg.get("result", {})
            raise Blocked(f"Playwright's tool server did not answer {method} within {timeout:g} s")

    def notify(self, method: str) -> None:
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method}) + "\n")
        self.p.stdin.flush()

    def start(self) -> list[dict]:
        self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "harness-second-model", "version": "1"}}, 120)
        self.notify("notifications/initialized")
        return self.request("tools/list", {}, 120).get("tools", [])

    def call(self, name: str, args: dict) -> str:
        res = self.request("tools/call", {"name": name, "arguments": args})
        text = "\n".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
        if res.get("isError"):
            raise RuntimeError(text[:600] or "the tool reported an error")
        return text[:TOOL_TEXT_LIMIT] + (f"\n... ({len(text) - TOOL_TEXT_LIMIT} more characters cut)" if len(text) > TOOL_TEXT_LIMIT else "")

    def close(self) -> None:
        ai_test.kill_tree(self.p)
        self.log.close()


def agent(pw_dir: Path, name: str) -> tuple[str, list[str]]:
    """(instructions, tool names) from Playwright's own agent file, as init-agents wrote it."""
    text = (pw_dir / ".claude" / "agents" / f"{name}.md").read_text(encoding="utf-8")
    parts = text.split("---", 2)
    head, body = (parts[1], parts[2]) if len(parts) == 3 else ("", text)
    tools_line = next((l for l in head.splitlines() if l.startswith("tools:")), "")
    tools = [t.strip().split("__")[-1] for t in tools_line[6:].split(",") if "mcp__playwright-test__" in t]
    return body.strip(), tools


# ── one agent loop ───────────────────────────────────────────────────────────────────────────────────
def run_phase(model, server: ToolServer, system: str, prompt: str, tools: list[dict], local: dict, guard,
              max_turns: int, transcript: list) -> str:
    """The model calls tools until it stops calling them. Returns its last text."""
    messages: list[dict] = [{"role": "user", "content": prompt}]
    for _ in range(max_turns):
        out = model.complete(system, messages, tools)
        messages.append({"role": "assistant", "content": out.get("text", ""), "tool_calls": out.get("tool_calls", [])})
        transcript.append({"assistant": out.get("text", ""), "calls": [c["name"] for c in out.get("tool_calls", [])]})
        if not out.get("tool_calls"):
            return out.get("text", "")
        for call in out["tool_calls"]:
            refused = guard(call["name"], call.get("args", {}))
            try:
                if refused:
                    raise RuntimeError(refused)
                if call["name"] in local:
                    result = local[call["name"]](call.get("args", {}))
                else:
                    result = server.call(call["name"], call.get("args", {}))
            except (RuntimeError, OSError) as exc:
                result = f"ERROR: {exc}"
            transcript.append({"tool": call["name"], "result": result[:300]})
            messages.append({"role": "tool", "tool_call_id": call["id"], "name": call["name"], "content": result})
    raise Blocked(f"the second model did not finish within {max_turns} turns")


# ── main ─────────────────────────────────────────────────────────────────────────────────────────────
def main(argv: list[str]) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(prog="harness second-model")
    ap.add_argument("ticket")
    ap.add_argument("--out", help="where to write result.json (default: the run's evidence folder)")
    args = ap.parse_args(argv)
    if not ai_test.TICKET_RE.match(args.ticket):
        return ai_test.stop(f"'{args.ticket}' is not a usable ticket id.")

    root = repo_root()
    cfg = config.load(root / config.CONFIG_NAME) if (root / config.CONFIG_NAME).is_file() else dict(config.DEFAULTS)
    get = lambda key: cfg.get(f"harness.aiTest.{key}", "")  # noqa: E731
    pw_dir = (root / get("playwrightDir")).resolve()
    base_url = get("baseUrl")
    first_folder = (root / get("specDir")).resolve() / args.ticket.lower() if get("specDir") else pw_dir / "tests" / "ai" / args.ticket.lower()
    folder = pw_dir / "tests" / "ai-second" / args.ticket.lower()
    rel_pw = folder.relative_to(pw_dir).as_posix()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = evidence.folder(root) / "second-model" / args.ticket / stamp
    run_dir.mkdir(parents=True, exist_ok=True)
    out_path = Path(args.out) if args.out else run_dir / "result.json"
    rec = {"schemaVersion": "1.0", "kind": "second-model", "ticket": args.ticket, "provider": "", "model": "",
           "overall": "BLOCKED", "reason": "", "acs": [], "problems": [],
           "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds")}

    def finish(code: int) -> int:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(rec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        lines = [f"# Second model — {args.ticket}", "", f"Overall: **{rec['overall']}**", "",
                 f"- Model: {rec['model'] or '—'} ({rec['provider'] or 'none'})"]
        if rec["reason"]:
            lines += ["", f"Reason: {rec['reason']}"]
        if rec["acs"]:
            lines += ["", "| Criterion | Verdict | Tests |", "|---|---|---|"]
            lines += [f"| {a['ac']} | {a['verdict']} | {len(a['tests'])} |" for a in rec["acs"]]
        lines += [f"- {p}" for p in rec["problems"]]
        (run_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        print("\n".join(lines))
        print(f"harness second-model: {rec['overall']} — result: {out_path.as_posix()}")
        return code

    def block(reason: str) -> int:
        rec["overall"], rec["reason"] = "BLOCKED", reason
        return finish(2)

    try:
        model = make_model(cfg)
    except Blocked as exc:
        return block(str(exc))
    rec["provider"], rec["model"] = model.name, model.model

    plan_path = first_folder / "plan.md"
    acs = ai_test.criteria(plan_path)
    if not acs:
        return block(f"no acceptance criteria in the committed plan {plan_path.relative_to(root).as_posix()} — the "
                     "developer's reviewed tests must be on this branch")
    host = (urllib.parse.urlsplit(base_url).hostname or "").lower()
    allowed = [h.strip().lower() for h in get("allowedHosts").split(",") if h.strip()]
    if not base_url or host not in allowed:
        return block(f"the application address {base_url or '(unset)'} is not in harness.aiTest.allowedHosts")
    mcp = json.loads((pw_dir / ".mcp.json").read_text(encoding="utf-8")).get("mcpServers", {}).get("playwright-test")
    if not mcp:
        return block("Playwright's tool server is not set up (.mcp.json) — run npx playwright init-agents")

    env = changed.clean_env({"HARNESS_PROJECT_ROOT": root.as_posix()})
    env.update(dict(kv.split("=", 1) for kv in get("env").split(",") if "=" in kv))
    try:
        timeout_s = float(get("timeoutMinutes")) * 60
        max_turns = int(cfg.get("harness.secondModel.maxTurns", "") or 60)
        per_ac = int(get("testsPerAc"))
    except ValueError as exc:
        return block(f"a number in the settings is not a number: {exc}")

    app = None
    if not ai_test.reachable(base_url):
        start = get("startCommand")
        if not start:
            return block(f"{base_url} is not answering and there is no harness.aiTest.startCommand")
        app, err = ai_test.start_app(start, root, base_url, float(get("startTimeoutSeconds")), run_dir / "app.log", env)
        if app is None:
            return block(err)
    server = None
    try:
        prep = get("prepareCommand")
        if prep:
            r, out = ai_test.bash(prep, pw_dir, env, timeout_s)
            (run_dir / "prepare.log").write_text(f"$ {prep}\n\n{out}\n[exit {r}]\n", encoding="utf-8")
            if r != 0:
                return block(f"harness.aiTest.prepareCommand failed (exit {r})")
        if folder.is_dir():
            for old in folder.glob("**/*"):
                if old.is_file():
                    old.unlink()
        folder.mkdir(parents=True, exist_ok=True)

        server_cmd = [mcp["command"], *mcp.get("args", [])]
        if os.environ.get("HARNESS_SECOND_TOOL_SERVER"):   # self-test seam: a stand-in for Playwright's server
            import shlex
            server_cmd = shlex.split(os.environ["HARNESS_SECOND_TOOL_SERVER"])
        server = ToolServer(server_cmd, pw_dir, env, run_dir / "tool-server.log")
        catalog = {t["name"]: t for t in server.start()}
        origin = urllib.parse.urlsplit(base_url)
        results = run_dir / "playwright-results.json"
        run_cmd = f"npx playwright test {rel_pw} {get('runArgs')}".strip() + " --reporter=list,json"
        run_cmd = os.environ.get("HARNESS_SECOND_RUN_CMD", run_cmd)   # self-test seam: a stand-in for npx

        def guard(name: str, a: dict) -> str | None:
            if name == "browser_navigate":
                u = urllib.parse.urlsplit(urllib.parse.urljoin(base_url, str(a.get("url", ""))))
                if (u.scheme, u.netloc) != (origin.scheme, origin.netloc):
                    return f"{u.scheme}://{u.netloc} is outside the application under test ({base_url})"
            if name in ("generator_write_test", "planner_save_plan"):
                target = str(a.get("fileName", ""))
                resolved = (pw_dir / target).resolve()
                if folder.resolve() not in resolved.parents:
                    return f"writing {target} is not allowed: write only inside {rel_pw}/"
            return None

        def run_tests(_a: dict) -> str:
            if results.exists():
                results.unlink()
            r, out = ai_test.bash(run_cmd, pw_dir, dict(env, PLAYWRIGHT_JSON_OUTPUT_NAME=str(results)), timeout_s)
            return f"exit {r}\n{out[-4000:]}"

        def tool_list(names: list[str], extra: list[dict]) -> list[dict]:
            out = [{"name": n, "description": catalog[n].get("description", ""), "parameters": catalog[n].get("inputSchema", {})}
                   for n in names if n in catalog]
            return out + extra

        ac_text = "\n".join(f"- {a}: {t}" for a, t in acs)
        rules = ai_test.RULES.format(per_ac=per_ac, base_url=base_url)
        transcript: list = []
        seed = get("seed")

        plan_system, plan_tools = agent(pw_dir, "playwright-test-planner")
        say = ai_test.say
        say(f"harness second-model: {model.model} — planner")
        run_phase(model, server, plan_system,
                  f"Create a test plan for ticket {args.ticket} and save it with planner_save_plan as "
                  f"{rel_pw}/plan.md. Seed: {seed}. The acceptance criteria:\n{ac_text}\n\n{rules}",
                  tool_list(plan_tools, []), {}, guard, max_turns, transcript)
        gen_system, gen_tools = agent(pw_dir, "playwright-test-generator")
        say(f"harness second-model: {model.model} — generator")
        run_phase(model, server, gen_system,
                  f"Write one Playwright test for every scenario in {rel_pw}/plan.md with generator_write_test, every "
                  f"file inside {rel_pw}/. Import test and expect the way the seed {seed} does.\n\n{rules}",
                  tool_list(gen_tools, []), {}, guard, max_turns, transcript)
        say(f"harness second-model: {model.model} — run")
        run_tool = {"name": "run_tests", "description": f"Run this ticket's Playwright tests once ({run_cmd}).",
                    "parameters": {"type": "object", "properties": {}}}
        run_phase(model, server, "You run Playwright tests and report the result.",
                  "Run the tests for this ticket exactly once with run_tests, then report each test's result.",
                  [run_tool], {"run_tests": run_tests}, lambda n, a: None, 5, transcript)
        (run_dir / "transcript.json").write_text(json.dumps(transcript, indent=2), encoding="utf-8")

        specs = sorted(folder.glob("**/*.spec.ts"))
        if not specs:
            return block(f"the second model wrote no tests into {rel_pw}")
        if not results.is_file():
            return block("Playwright wrote no result file: the second model never ran the tests")
        tests = ai_test.read_results(results)
        overall, rows, problems = ai_test.judge(acs, tests, [p.relative_to(pw_dir).as_posix() for p in specs])
        rec.update(overall=overall, acs=rows, problems=problems,
                   specFiles=[p.relative_to(root).as_posix() for p in specs])
        return finish({"PASS": 0, "FAIL": 1}.get(overall, 2))
    except Blocked as exc:
        return block(str(exc))
    finally:
        if server is not None:
            server.close()
        if app is not None:
            ai_test.kill_tree(app)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
