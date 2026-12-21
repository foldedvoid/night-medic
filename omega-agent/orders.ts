// Pure round-order builders for the Night Medic dispatcher.
//
// Keeping the prompts here makes dispatch.ts orchestration-only and lets
// node:test assert every order's wording without running the agent runtime.

export const RETRY_HINT =
  " Failed tickets exist and the retry tool is available: you may call night_medic_retry_failed once.";

export const RESUME_RECOVER_PREFIX =
  "Resuming the saved shift; expired leases were already recovered first. ";

function withResume(order: string, resumed: boolean): string {
  return resumed ? RESUME_RECOVER_PREFIX + order : order;
}

export function checkpointOrder(
  round: number,
  deadline: string,
  retryAvailable = false,
  resumed = false
): string {
  const retryHint = retryAvailable ? RETRY_HINT : "";
  return withResume(
    `Checkpoint round ${round}. Deadline ${deadline}. Call night_medic_checkpoint ` +
    `(recover expired leases, re-scout SonarQube, status, report).${retryHint} Then, if claimable ` +
    `tickets remain and budget allows, call night_medic_run_one exactly once to dispatch the next ` +
    `ticket. Summarize what the tools returned; cite counts and cost from evidence only.`,
    resumed
  );
}

export function dispatchOrder(round: number, deadline: string, resumed = false): string {
  return withResume(
    `Dispatch round ${round}. Deadline ${deadline}. Call night_medic_status, then ` +
    `night_medic_run_one exactly once (Tirion fixes; merge only via tests+gate inside run_one), ` +
    `then night_medic_status again. If run_one reports no claimable tickets or budget exhausted, ` +
    `say so plainly. Summarize ticket outcome and counts from tool evidence only.`,
    resumed
  );
}

export function stopOrder(): string {
  return (
    "An operator requested a graceful stop (logs/STOP). Call night_medic_checkpoint " +
    "(recover, scout, status, report), then summarize fixed/failed/escalated/outstanding " +
    "and recorded cost vs budget from tool evidence only. Do not dispatch new tickets."
  );
}

export function deadlineOrder(): string {
  return (
    "The shift deadline has passed. Call night_medic_checkpoint once (recover, scout, status, " +
    "report), then summarize fixed/failed/escalated/outstanding and recorded cost vs budget " +
    "from tool evidence only. Do not dispatch new tickets."
  );
}

export function budgetOrder(): string {
  return (
    "The budget fuse is exhausted. Call night_medic_report and summarize the shift from tool " +
    "evidence. Do not dispatch new tickets."
  );
}

export function retryOrder(): string {
  return (
    "The queue is empty but failed tickets exist. Call night_medic_retry_failed once, then " +
    "night_medic_status, and dispatch one ticket with night_medic_run_one if any reopened."
  );
}

export function queueDrainedOrder(): string {
  return (
    "No claimable tickets remain. Call night_medic_checkpoint, then write the final shift " +
    "summary from tool evidence (fixed/failed/escalated/outstanding/cost)."
  );
}

export function stalledOrder(): string {
  return (
    "Dispatch has stalled for 3 rounds. Call night_medic_checkpoint and summarize the stall " +
    "and current counts from tool evidence for the human. Do not dispatch more tickets."
  );
}
