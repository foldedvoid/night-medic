// Night Medic dispatcher: Omega runs the night shift.
//
// Omega (DeepSeek via @future-agi/omega-core) owns scheduling decisions each
// round: recover, scout, dispatch one ticket, checkpoint, bounded retry,
// morning report. Deterministic guardrails in this file only enforce the
// shift deadline, the budget cap, progress verification and restart resume;
// they never merge code (merges happen inside run_one behind tests+gate).
//
// Usage:
//   DEEPSEEK_API_KEY=... tsx dispatch.ts --hours 6.25 [--once] [--state PATH]
// State (startedAt/deadline/rounds) persists in logs/night-shift-state.json
// so a kill -9 + watchdog restart resumes the same shift and deadline.
import { execFile } from "node:child_process";
import { appendFileSync, existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import {
  OmegaRuntime,
  ProviderRegistry,
  SkillRegistry,
  ToolRegistry,
  chatCompletionsModel,
  type AgentSpec
} from "@future-agi/omega-core";
import agentJson from "./omega.agent.json" with { type: "json" };
import { nightMedicTools } from "./tools.js";
import { scaffoldSkills } from "./skills.js";
import { normalizeState, type ShiftState } from "./state.js";
import { budgetExhausted, parseBalanceCny } from "./helpers.js";
import {
  budgetOrder,
  checkpointOrder,
  deadlineOrder,
  dispatchOrder,
  queueDrainedOrder,
  retryOrder,
  stalledOrder,
  stopOrder
} from "./orders.js";

const exec = promisify(execFile);
const REPO_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const LOG_DIR = resolve(REPO_ROOT, "logs");
const SHIFT_LOG = resolve(LOG_DIR, "night-shift.jsonl");
const SUMMARY_PATH = resolve(LOG_DIR, "shift-summary.json");
const STOP_FILE = resolve(LOG_DIR, "STOP");

function arg(name: string, fallback: string): string {
  const i = process.argv.indexOf(name);
  return i >= 0 && process.argv[i + 1] ? process.argv[i + 1] : fallback;
}
const HOURS = parseFloat(arg("--hours", "6.15"));
const ONCE = process.argv.includes("--once");
const STATE_PATH = resolve(REPO_ROOT, arg("--state", "logs/night-shift-state.json"));
let resumePending = false;

function log(event: string, fields: Record<string, unknown> = {}): void {
  mkdirSync(LOG_DIR, { recursive: true });
  const entry = { ts: new Date().toISOString(), event, ...fields };
  appendFileSync(SHIFT_LOG, JSON.stringify(entry) + "\n", "utf-8");
  console.log(`[dispatch ${entry.ts}] ${event} ${JSON.stringify(fields)}`);
}

function loadState(): ShiftState {
  const now = new Date();
  const defaults = {
    startedAt: now.toISOString(),
    deadline: new Date(now.getTime() + HOURS * 3600_000).toISOString(),
    gateMode: process.env.NM_ALLOW_NO_GATE === "1" ? "tests-only" : "sonar",
    lastCheckpointAt: new Date(0).toISOString()
  };
  if (existsSync(STATE_PATH)) {
    const s = normalizeState(JSON.parse(readFileSync(STATE_PATH, "utf-8")), defaults);
    if (s.ended) { process.exit(0); }
    saveState(s);
    resumePending = true;
    log("shift.resume", { version: s.version, startedAt: s.startedAt, deadline: s.deadline, rounds: s.rounds });
    return s;
  }
  const s = normalizeState({}, defaults);
  saveState(s);
  log("shift.start", { startedAt: s.startedAt, deadline: s.deadline, hours: HOURS, gateMode: s.gateMode });
  return s;
}
function saveState(s: ShiftState): void {
  mkdirSync(dirname(STATE_PATH), { recursive: true });
  writeFileSync(STATE_PATH + ".tmp", JSON.stringify(s, null, 2) + "\n", "utf-8");
  renameSync(STATE_PATH + ".tmp", STATE_PATH);
}

interface LedgerStatus { open: number; claimed: number; done: number; failed: number; escalated: number; spent: number; cap: number; affordableCalls: number; }
function writeSummary(state: ShiftState | null, status: LedgerStatus | null): void {
  const summary = {
    startedAt: state?.startedAt ?? null,
    deadline: state?.deadline ?? null,
    rounds: state?.rounds ?? 0,
    checkpoints: state?.checkpoints ?? 0,
    gateMode: state?.gateMode ?? (process.env.NM_ALLOW_NO_GATE === "1" ? "tests-only" : "sonar"),
    open: status?.open ?? 0,
    claimed: status?.claimed ?? 0,
    done: status?.done ?? 0,
    failed: status?.failed ?? 0,
    escalated: status?.escalated ?? 0,
    spent: status?.spent ?? 0,
    cap: status?.cap ?? 0
  };
  mkdirSync(LOG_DIR, { recursive: true });
  writeFileSync(SUMMARY_PATH, JSON.stringify(summary, null, 2) + "\n", "utf-8");
}
async function ledgerStatus(): Promise<LedgerStatus> {
  const { stdout } = await exec("python3", ["-m", "night_medic.cli", "status"],
    { cwd: REPO_ROOT, env: process.env, timeout: 60_000 });
  const num = (label: string) => {
    const m = stdout.match(new RegExp(`^${label}:\\s*(\\d+)`, "m"));
    return m ? parseInt(m[1], 10) : 0;
  };
  const cost = stdout.match(/cost: ¥([\d.]+) \/ ¥([\d.]+)/);
  const affordable = stdout.match(/affordable calls: (\d+)/);
  return {
    open: num("open"), claimed: num("claimed"), done: num("done"),
    failed: num("failed"), escalated: num("escalated"),
    spent: cost ? parseFloat(cost[1]) : 0,
    cap: cost ? parseFloat(cost[2]) : parseFloat(process.env.NM_BUDGET_CNY ?? "18"),
    affordableCalls: affordable ? parseInt(affordable[1], 10) : 0
  };
}
async function ticketStatus(id: string): Promise<string> {
  try {
    const { stdout } = await exec("python3", ["-c",
      "import sqlite3,sys; c=sqlite3.connect('night_medic.db');" +
      "r=c.execute('select status from tickets where id=?',(sys.argv[1],)).fetchone();" +
      "print(r[0] if r else 'missing')", id],
      { cwd: REPO_ROOT, env: process.env, timeout: 30_000 });
    return stdout.trim();
  } catch { return "unknown"; }
}

// Global hard floor anchored to the real DeepSeek balance (not the
// per-shift reserve ledger): resetting the shift ledger must never reset
// the owner's total $5 ceiling.  NM_BALANCE_FLOOR_CNY is the balance at
// which dispatch stops; unset disables the check (local drills).
async function deepseekBalanceCny(): Promise<number | null> {
  const key = process.env.DEEPSEEK_API_KEY;
  if (!key) return null;
  for (let attempt = 1; attempt <= 3; attempt++) {
    try {
      const res = await fetch("https://api.deepseek.com/user/balance", {
        headers: { Authorization: `Bearer ${key}` },
        signal: AbortSignal.timeout(10_000)
      });
      if (!res.ok) throw new Error(`balance HTTP ${res.status}`);
      return parseBalanceCny(await res.json());
    } catch {
      if (attempt < 3) await new Promise((r) => setTimeout(r, 1000 * attempt));
    }
  }
  return null;
}

function buildRuntime(): OmegaRuntime {
  const apiKey = process.env.DEEPSEEK_API_KEY;
  if (!apiKey) throw new Error("DEEPSEEK_API_KEY not set; launch via with-deepseek.py");
  const provider = chatCompletionsModel({
    id: "deepseek",
    model: "deepseek-chat",
    baseUrl: "https://api.deepseek.com/v1",
    apiKey
  });
  const tools = new ToolRegistry();
  for (const t of nightMedicTools) tools.register(t);
  const skills = new SkillRegistry();
  for (const s of scaffoldSkills) skills.register(s);
  return new OmegaRuntime({ providers: new ProviderRegistry().register(provider), tools, skills });
}

// Spec on disk names deepseek:deepseek-chat (Omega CLI routing); the SDK
// provider registered above is id "deepseek", so override for this runtime.
const agent = { ...(agentJson as AgentSpec), model: "deepseek" } as AgentSpec;

async function omegaRound(runtime: OmegaRuntime, state: ShiftState, kind: string, order: string): Promise<string> {
  const started = Date.now();
  const output = await runtime.run(agent, {
    input: order,
    sessionId: `night-shift-${kind}-${state.rounds}`,
    userId: "night-medic-dispatcher",
    workspaceId: "night-medic"
  });
  const content = typeof output.content === "string" ? output.content : JSON.stringify(output.content);
  log("omega.round_done", {
    kind, round: state.rounds, seconds: Math.round((Date.now() - started) / 1000),
    runId: (output as { runId?: string }).runId ?? null,
    summary: content.slice(0, 500)
  });
  return content;
}

let activeState: ShiftState | null = null;

async function main(): Promise<void> {
  const state = loadState();
  activeState = state;
  try { await exec("python3", ["-m", "night_medic.cli", "recover"], { cwd: REPO_ROOT, env: process.env, timeout: 60_000 }); log("shift.recovered", {}); } catch {}
  const runtime = buildRuntime();
  let noProgress = 0;

  while (true) {
    const resumed = resumePending;
    resumePending = false;
    if (existsSync(STOP_FILE)) {
      log("shift.stop_file", { rounds: state.rounds });
      await omegaRound(runtime, state, "final", stopOrder());
      break;
    }
    const now = Date.now();
    const deadline = Date.parse(state.deadline);
    if (now >= deadline) {
      log("shift.deadline", { rounds: state.rounds });
      await omegaRound(runtime, state, "final", deadlineOrder());
      break;
    }
    const before = await ledgerStatus();
    log("shift.status", { ...before, minutesLeft: Math.round((deadline - now) / 60000) });
    if (budgetExhausted(before)) {
      log("shift.budget_exhausted", { spent: before.spent, cap: before.cap, affordableCalls: before.affordableCalls });
      await omegaRound(runtime, state, "final", budgetOrder());
      break;
    }
    const balanceFloor = parseFloat(process.env.NM_BALANCE_FLOOR_CNY ?? "");
    if (Number.isFinite(balanceFloor) && balanceFloor > 0) {
      const balance = await deepseekBalanceCny();
      log("shift.balance", { balanceCny: balance, floorCny: balanceFloor });
      if (balance !== null && balance <= balanceFloor) {
        log("shift.budget_exhausted", { reason: "balance_floor", balanceCny: balance, floorCny: balanceFloor });
        await omegaRound(runtime, state, "final", budgetOrder());
        break;
      }
    }
    // Once NM-108 (tokenless Sonar gate) has merged, stop bypassing the gate.
    if (state.gateMode === "tests-only" && ["done", "missing"].includes(await ticketStatus("NM-108"))) {
      delete process.env.NM_ALLOW_NO_GATE;
      state.gateMode = "sonar-tokenless";
      saveState(state);
      log("shift.gate_mode", { gateMode: state.gateMode, reason: "NM-108 merged" });
    }

    const checkpointDue =
      state.rounds === 0 ||
      now - Date.parse(state.lastCheckpointAt) >= 55 * 60_000 ||
      (before.open === 0 && before.claimed === 0);
    state.rounds += 1;

    let roundContent = "";
    if (checkpointDue) {
      state.checkpoints += 1;
      state.lastCheckpointAt = new Date().toISOString();
      const retryAvailable = !state.retryUsed && before.failed > 1 && ["done", "missing"].includes(await ticketStatus("NM-114"));
      roundContent = await omegaRound(runtime, state, "checkpoint",
        checkpointOrder(state.rounds, state.deadline, retryAvailable, resumed));
      if (retryAvailable) { state.retryUsed = true; }
    } else {
      roundContent = await omegaRound(runtime, state, "dispatch",
        dispatchOrder(state.rounds, state.deadline, resumed));
    }
    saveState(state);

    // Dirty working tree (e.g. VM restart mid-ticket left uncommitted
    // edits): fixer now refuses without claiming, but looping dispatch
    // rounds would still spin. Wait for an operator to clean the tree
    // instead of burning rounds/tickets; resume automatically after.
    if (roundContent.includes("dirty_tree")) {
      log("shift.dirty_tree_wait", { rounds: state.rounds, waitSeconds: 300 });
      noProgress = 0;
      const waitMs = Math.min(300_000, Math.max(0, deadline - Date.now()));
      if (waitMs > 0) await new Promise((r) => setTimeout(r, waitMs));
      continue;
    }

    const after = await ledgerStatus();
    const progressed =
      after.done + after.failed + after.escalated > before.done + before.failed + before.escalated ||
      after.open < before.open || after.spent > before.spent;
    log("shift.progress", { progressed, before, after });
    if (progressed) {
      noProgress = 0;
    } else {
      noProgress += 1;
      log("shift.no_progress", { streak: noProgress });
      if (after.open === 0 && after.claimed === 0) {
        // Queue drained before deadline: one retry round, then honest stop.
        if (!state.retryUsed && after.failed > 0 && ["done", "missing"].includes(await ticketStatus("NM-114"))) {
          state.retryUsed = true; saveState(state);
          await omegaRound(runtime, state, "retry", retryOrder());
          continue;
        }
        if ((state.findingsUsed ?? 0) < 3 && deadline - Date.now() > 45 * 60_000) {
          state.findingsUsed = (state.findingsUsed ?? 0) + 1; saveState(state);
          try {
            const { stdout } = await exec("python3", ["scripts/findings.py"],
              { cwd: REPO_ROOT, env: process.env, timeout: 420_000 });
            log("shift.findings", { output: stdout.trim().slice(-1000) });
          } catch (err) {
            log("shift.findings_failed", { error: String(err).slice(0, 500) });
          }
          const refilled = await ledgerStatus();
          if (refilled.open > 0) { noProgress = 0; continue; }
        }
        log("shift.queue_drained", { rounds: state.rounds });
        await omegaRound(runtime, state, "final", queueDrainedOrder());
        break;
      }
      if (noProgress >= 3) {
        log("shift.stalled_stop", { streak: noProgress });
        await omegaRound(runtime, state, "final", stalledOrder());
        break;
      }
    }
    if (ONCE) { log("shift.once_done", { rounds: state.rounds }); break; }
  }
  const end = await ledgerStatus().catch(() => null);
  if (!ONCE) { state.ended = true; saveState(state); }
  log("shift.end", { rounds: state.rounds, checkpoints: state.checkpoints, status: end });
  writeSummary(state, end);
}

main().catch(async (err) => {
  log("shift.fatal", { error: String(err).slice(0, 1000) });
  const end = await ledgerStatus().catch(() => null);
  writeSummary(activeState, end);
  process.exit(1);
});
