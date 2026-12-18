import { execFile } from "node:child_process";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { jsonObjectSchema, tool, type JsonObject } from "@future-agi/omega-core";

const run = promisify(execFile);
// Omega is the night-shift dispatcher: it owns scheduling decisions and
// evidence, while the Python loop owns the ledger, Tirion fixes and merges.
const REPO_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const PROJECT = process.env.SONAR_PROJECT_KEY ?? "foldedvoid_night-medic";

async function nightMedic(args: string[]): Promise<JsonObject> {
  try {
    const { stdout, stderr } = await run(
      "python3",
      ["-m", "night_medic.cli", ...args],
      { cwd: REPO_ROOT, timeout: 20 * 60 * 1000, env: process.env }
    );
    return { ok: true, args, stdout: stdout.trim().slice(-4000), stderr: stderr.trim().slice(-1000) };
  } catch (err) {
    const e = err as { stdout?: string; stderr?: string; code?: number };
    return {
      ok: false,
      args,
      code: e.code ?? -1,
      stdout: (e.stdout ?? "").trim().slice(-4000),
      stderr: (e.stderr ?? "").trim().slice(-1000)
    };
  }
}

const empty = jsonObjectSchema({}, { additionalProperties: false });
const annotations = (readOnly: boolean) => ({
  title: "Night Medic",
  readOnly,
  destructive: false,
  idempotent: readOnly,
  risk: readOnly ? ("low" as const) : ("medium" as const),
  approval: { mode: "never" as const, reason: "Local ledger/branch operations only; merges are quality-gated." },
  evidence: { required: true, kinds: ["content_preview"], maxPreviewChars: 4000 },
  provenance: { kind: "local" as const, source: "night-medic" }
});

export const nightMedicTools = [
  tool({
    name: "night_medic_status",
    description: "Ledger counts, spend vs budget cap. Call before dispatching work.",
    inputSchema: empty,
    annotations: annotations(true),
    async execute() { return nightMedic(["status"]); }
  }),
  tool({
    name: "night_medic_scout",
    description: "Pull unresolved SonarQube Cloud issues into the ledger.",
    inputSchema: empty,
    annotations: annotations(false),
    async execute() { return nightMedic(["scout", "--sonar", "--project", PROJECT]); }
  }),
  tool({
    name: "night_medic_recover",
    description: "Recover tickets whose lease expired (crash/kill -9 resume) before dispatching.",
    inputSchema: empty,
    annotations: annotations(false),
    async execute() { return nightMedic(["recover"]); }
  }),
  tool({
    name: "night_medic_run_one",
    description: "Dispatch one ticket: Tirion fixes on a branch, tests + Sonar quality gate must pass before merge. Budget fuse may refuse.",
    inputSchema: empty,
    annotations: annotations(false),
    async execute() { return nightMedic(["run-one", "--project", PROJECT]); }
  }),
  tool({
    name: "night_medic_report",
    description: "Write the morning report from the ledger (fixed/failed/escalated/cost).",
    inputSchema: empty,
    annotations: annotations(false),
    async execute() { return nightMedic(["report"]); }
  })
];
