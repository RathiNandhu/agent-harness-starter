#!/usr/bin/env node
/**
 * run-ac — the harness's acceptance-criteria step for one ticket (qa.config.yaml e2e.ticketCommand).
 *
 *   node scripts/run-ac.mjs RV-3907
 *
 * 1. Reads data/acceptance/<TICKET>.yaml (the ticket's criteria) and validates it.
 * 2. When the harness asked for case results (QA_CASE_RESULTS_DIR), writes the criteria as
 *    acceptance-criteria.json beside them, so tools/qa-workflow/ac_coverage.py can join every criterion
 *    to its check's verdict and proof without a YAML library.
 * 3. Runs ONLY tests/ac/<ticket>.ac.spec.ts, on the LOCAL build of this checkout (LOCAL_APP=1),
 *    for the manifest's roles, keeping a screenshot and video of every case (PW_PROOF=1).
 *
 * Exit codes follow the harness contract: Playwright's own code is passed through (0 pass, 1 a check
 * failed); a missing or invalid manifest exits 2 — BLOCKED, never a pass or a fail.
 */
import { spawnSync } from 'node:child_process';
import { existsSync, readFileSync, writeFileSync, mkdirSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import yaml from 'js-yaml';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const CHECKS = new Set(['playwright', 'manual']);

function blocked(message) {
  process.stderr.write(`run-ac: ${message}\n`);
  process.exit(2);
}

const ticket = (process.argv[2] ?? '').trim().toUpperCase();
if (!/^[A-Z][A-Z0-9]*-\d+$/.test(ticket)) blocked('usage: node scripts/run-ac.mjs <TICKET-ID>');

const manifestPath = resolve(ROOT, 'data', 'acceptance', `${ticket}.yaml`);
if (!existsSync(manifestPath)) {
  blocked(`no acceptance criteria recorded for ${ticket} — add data/acceptance/${ticket}.yaml (copied from the Jira ticket).`);
}

let manifest;
try {
  manifest = yaml.load(readFileSync(manifestPath, 'utf8'));
} catch (err) {
  blocked(`data/acceptance/${ticket}.yaml is not valid YAML: ${err.message}`);
}

const problems = [];
if (manifest?.ticket !== ticket) problems.push(`"ticket" is ${JSON.stringify(manifest?.ticket)}, expected ${ticket}`);
const criteria = Array.isArray(manifest?.criteria) ? manifest.criteria : [];
if (!criteria.length) problems.push('"criteria" is empty — a ticket with no criteria has nothing to pass');
const seen = new Set();
for (const [i, c] of criteria.entries()) {
  const at = `criteria[${i}]`;
  if (!/^AC-\d{2,3}$/.test(c?.id ?? '')) problems.push(`${at}: id ${JSON.stringify(c?.id)} is not AC-NN`);
  else if (seen.has(c.id)) problems.push(`${at}: id ${c.id} repeats`);
  seen.add(c?.id);
  if (!String(c?.text ?? '').trim()) problems.push(`${at}: no text`);
  if (!CHECKS.has(c?.check)) problems.push(`${at}: check must be playwright or manual, got ${JSON.stringify(c?.check)}`);
  if (c?.check === 'manual' && !String(c?.reason ?? '').trim()) problems.push(`${at}: a manual criterion needs a reason`);
}
if (problems.length) blocked(`data/acceptance/${ticket}.yaml is invalid:\n  - ${problems.join('\n  - ')}`);

const roles = Array.isArray(manifest.roles) && manifest.roles.length ? manifest.roles : (process.env.QA_AC_DEFAULT_PROJECTS ?? '').split(',').filter(Boolean);

// Hand the criteria to the harness (only inside a harness run — a manual run writes nothing there).
const resultsDir = process.env.QA_CASE_RESULTS_DIR;
if (resultsDir) {
  const out = resolve(resultsDir, '..', 'acceptance-criteria.json');
  mkdirSync(dirname(out), { recursive: true });
  writeFileSync(
    out,
    JSON.stringify(
      {
        ticket,
        source: manifest.source ?? null,
        // YAML reads a bare date as a Date; keep it as the plain YYYY-MM-DD the file holds.
        capturedAt:
          manifest.capturedAt instanceof Date
            ? manifest.capturedAt.toISOString().slice(0, 10)
            : manifest.capturedAt
              ? String(manifest.capturedAt)
              : null,
        manifest: `data/acceptance/${ticket}.yaml`,
        roles,
        criteria: criteria.map((c) => ({ id: c.id, text: String(c.text).trim(), check: c.check, reason: c.reason ? String(c.reason).trim() : null })),
      },
      null,
      2,
    ),
    'utf8',
  );
}

const pattern = `${ticket.toLowerCase()}\\.ac\\.spec`;
// No --reporter flag: it would REPLACE the configured reporters, including qa-case-reporter, which
// writes the per-case results and proof this step exists to produce.
const args = ['playwright', 'test', pattern, ...roles.map((r) => `--project=${r}`)];
const env = {
  ...process.env,
  LOCAL_APP: '1',
  PLAYWRIGHT_BASE_URL: process.env.PLAYWRIGHT_BASE_URL ?? `http://localhost:${process.env.LOCAL_APP_PORT ?? 3000}`,
  PW_AUTH_DIR: process.env.PW_AUTH_DIR ?? '.auth-local',
  PW_PROOF: '1',
};
process.stdout.write(`run-ac: ${ticket} — ${criteria.length} criteria, projects ${roles.join(', ') || 'all'}, local build\n`);
const run = spawnSync('npx', args, { cwd: ROOT, env, stdio: 'inherit', shell: true });
process.exit(run.status ?? 2);
