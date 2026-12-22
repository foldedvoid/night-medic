// Pure helpers shared by the Omega tool implementations.

export const ENV_ALLOWLIST: readonly string[] = [
  "PATH",
  "HOME",
  "TIRION_CMD",
  "SONAR_PROJECT_KEY",
  "DEEPSEEK_API_KEY",
  "TIRION_DEEPSEEK_KEY",
  // Egress proxy: this VM has no direct internet route, so Tirion and the
  // Sonar scout subprocesses need the proxy vars or every provider call
  // fails with a DNS error (2026-12-20 night shift burned NM-140..146).
  "HTTPS_PROXY",
  "HTTP_PROXY",
  "ALL_PROXY",
  "NO_PROXY",
  "https_proxy",
  "http_proxy",
  "all_proxy",
  "no_proxy"
];

export const STDOUT_MAX_CHARS = 4000;
export const STDERR_MAX_CHARS = 1000;

export type EnvSource = Readonly<Record<string, string | undefined>>;

export function subprocessEnv(source: EnvSource = process.env): Record<string, string> {
  const env: Record<string, string> = {};
  for (const [key, value] of Object.entries(source)) {
    if (value === undefined) continue;
    if (key.startsWith("NM_") || ENV_ALLOWLIST.includes(key)) env[key] = value;
  }
  return env;
}

export function truncateOutput(output: string | undefined, maxChars: number): string {
  const text = (output ?? "").trim();
  const limit = Number.isFinite(maxChars) ? Math.max(0, Math.trunc(maxChars)) : 0;
  return limit === 0 ? "" : text.slice(-limit);
}

export interface BudgetStatus {
  open: number;
  spent: number;
  cap: number;
  affordableCalls: number;
}

export interface LedgerStatus extends BudgetStatus {
  claimed: number;
  done: number;
  failed: number;
  escalated: number;
}

/** Parse `night_medic.cli status` stdout into ledger counts and budget state. */
export function parseLedgerStatus(stdout: string, fallbackCap: number): LedgerStatus {
  const num = (label: string) => {
    const m = stdout.match(new RegExp(`^${label}:\\s*(\\d+)`, "m"));
    return m ? parseInt(m[1], 10) : 0;
  };
  const cost = stdout.match(/cost: ¥([\d.]+) \/ ¥([\d.]+)/);
  const affordable = stdout.match(/affordable calls: (\d+)/);
  return {
    open: num("open"),
    claimed: num("claimed"),
    done: num("done"),
    failed: num("failed"),
    escalated: num("escalated"),
    spent: cost ? parseFloat(cost[1]) : 0,
    cap: cost ? parseFloat(cost[2]) : fallbackCap,
    affordableCalls: affordable ? parseInt(affordable[1], 10) : 0
  };
}

/** True when no further ticket reserve fits under the cap.
 * Checking only spent >= cap missed the 2026-12-21 stop: spent 27.99 of
 * cap 28 left affordable_calls 0, so dispatch hit budget_exhausted
 * and exited as stalled_stop instead of a clean budget stop. */
export function budgetExhausted(status: BudgetStatus): boolean {
  return status.spent >= status.cap ||
    (status.open > 0 && status.affordableCalls <= 0);
}

/** Parse DeepSeek GET /user/balance payload -> total balance CNY. */
export function parseBalanceCny(payload: unknown): number | null {
  const infos = (payload as { balance_infos?: unknown })?.balance_infos;
  if (!Array.isArray(infos)) return null;
  for (const info of infos as Array<Record<string, unknown>>) {
    if (info?.currency === "CNY") {
      const value = Number(info.total_balance);
      return Number.isFinite(value) ? value : null;
    }
  }
  return null;
}
