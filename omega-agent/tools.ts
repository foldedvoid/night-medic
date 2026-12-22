import { execFile } from "node:child_process";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { jsonObjectSchema, tool, type JsonObject } from "@future-agi/omega-core";
import {
  STDERR_MAX_CHARS,
  STDOUT_MAX_CHARS,
  subprocessEnv,
  truncateOutput
} from "./helpers.js";

const run = promisify(execFile);
// Omega is the night-shift dispatcher: it owns scheduling decisions and
// evidence, while the Python loop owns the ledger, Tirion fixes and merges.
const REPO_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const PROJECT = process.env.SONAR_PROJECT_KEY ?? "foldedvoid_night-medic";

export const DEFAULT_TOOL_TIMEOUT_MINUTES = 20;

export function toolTimeoutMs(source: NodeJS.ProcessEnv = process.env): number {
  const raw = source.NM_TOOL_TIMEOUT_MINUTES;
  if (raw === undefined) return DEFAULT_TOOL_TIMEOUT_MINUTES * 60 * 1000;
  const minutes = Number(raw.trim());
  if (raw.trim() === "" || !Number.isFinite(minutes) || minutes <= 0) {
    console.warn(
      `Invalid NM_TOOL_TIMEOUT_MINUTES=${JSON.stringify(raw)}; falling back to ${DEFAULT_TOOL_TIMEOUT_MINUTES} minutes.`
    );
    return DEFAULT_TOOL_TIMEOUT_MINUTES * 60 * 1000;
  }
  return minutes * 60 * 1000;
}

export function nightMedicCommand(args: string[]): string[] {
  return ["-m", "night_medic.cli", ...args];
}

async function nightMedic(args: string[]): Promise<JsonObject> {
  try {
    const { stdout, stderr } = await run(
      "python3",
      nightMedicCommand(args),
      { cwd: REPO_ROOT, timeout: toolTimeoutMs(), env: subprocessEnv() }
    );
    return {
      ok: true,
      args,
      stdout: truncateOutput(stdout, STDOUT_MAX_CHARS),
      stderr: truncateOutput(stderr, STDERR_MAX_CHARS)
    };
  } catch (err) {
    const e = err as { stdout?: string; stderr?: string; code?: number };
    return {
      ok: false,
      args,
      code: e.code ?? -1,
      stdout: truncateOutput(e.stdout, STDOUT_MAX_CHARS),
      stderr: truncateOutput(e.stderr, STDERR_MAX_CHARS)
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
  evidence: { required: true, kinds: ["content_preview"] as const, maxPreviewChars: 4000 },
  provenance: { kind: "local" as const, source: "night-medic" }
});

export function parseStatusJson(jsonResult: JsonObject): JsonObject | null {
  if (jsonResult.ok && typeof jsonResult.stdout === "string") {
    try {
      const parsed: unknown = JSON.parse(jsonResult.stdout);
      if (parsed !== null && typeof parsed === "object" && !Array.isArray(parsed)) {
        return parsed as JsonObject;
      }
    } catch {
      // Older CLIs do not support --json; fall back to human-readable output.
    }
  }
  return null;
}

async function nightMedicStatusJson(): Promise<JsonObject> {
  const jsonResult = await nightMedic(["status", "--json"]);
  const parsed = parseStatusJson(jsonResult);
  if (parsed !== null) {
    return { ok: true, args: jsonResult.args, json: parsed };
  }
  const fallback = await nightMedic(["status"]);
  return { ...fallback, json: null, degraded: true };
}

export const nightMedicTools = [
  tool({
    name: "night_medic_status",
    description: "Ledger counts, spend vs budget cap. Call before dispatching work.",
    inputSchema: empty,
    annotations: annotations(true),
    async execute() { return nightMedic(["status"]); }
  }),
  tool({
    name: "night_medic_status_json",
    description: "Ledger status as JSON when the CLI supports `status --json`; falls back to human-readable status otherwise.",
    inputSchema: empty,
    annotations: annotations(true),
    async execute() { return nightMedicStatusJson(); }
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
  }),
  tool({
    name: "night_medic_checkpoint",
    description:
      "Hourly checkpoint composite: recover lease-expired tickets, re-scout SonarQube " +
      "for fresh issues, snapshot status, and refresh the morning report. Call at shift " +
      "start, roughly hourly, and whenever dispatch stalls.",
    inputSchema: empty,
    annotations: annotations(false),
    async execute() {
      const recover = await nightMedic(["recover"]);
      const scout = await nightMedic(["scout", "--sonar", "--project", PROJECT]);
      const status = await nightMedic(["status"]);
      const report = await nightMedic(["report"]);
      return { ok: true, recover, scout, status, report };
    }
  }),
  tool({
    name: "night_medic_retry_failed",
    description:
      "Reset failed tickets back to open for one bounded retry round (attempts preserved). " +
      "Use at most once per shift, only after a checkpoint shows failures worth retrying.",
    inputSchema: empty,
    annotations: annotations(false),
    async execute() { return nightMedic(["retry-failed"]); }
  })
];
