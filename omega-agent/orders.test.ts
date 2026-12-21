import assert from "node:assert/strict";
import { test } from "node:test";

import {
  RESUME_RECOVER_PREFIX,
  RETRY_HINT,
  budgetOrder,
  checkpointOrder,
  deadlineOrder,
  dispatchOrder,
  queueDrainedOrder,
  retryOrder,
  stalledOrder,
  stopOrder
} from "./orders.js";

test("checkpointOrder renders round, deadline and optional retry hint", () => {
  assert.equal(
    checkpointOrder(3, "2026-12-21T06:00:00.000Z"),
    "Checkpoint round 3. Deadline 2026-12-21T06:00:00.000Z. Call night_medic_checkpoint " +
      "(recover expired leases, re-scout SonarQube, status, report). Then, if claimable " +
      "tickets remain and budget allows, call night_medic_run_one exactly once to dispatch the next " +
      "ticket. Summarize what the tools returned; cite counts and cost from evidence only."
  );
  assert.equal(
    checkpointOrder(4, "2026-12-21T07:00:00.000Z", true),
    "Checkpoint round 4. Deadline 2026-12-21T07:00:00.000Z. Call night_medic_checkpoint " +
      "(recover expired leases, re-scout SonarQube, status, report)." + RETRY_HINT +
      " Then, if claimable tickets remain and budget allows, call night_medic_run_one " +
      "exactly once to dispatch the next ticket. Summarize what the tools returned; " +
      "cite counts and cost from evidence only."
  );
});

test("resumed orders mention recover-first on resume", () => {
  assert.equal(
    checkpointOrder(5, "2026-12-21T08:00:00.000Z", false, true),
    RESUME_RECOVER_PREFIX +
      "Checkpoint round 5. Deadline 2026-12-21T08:00:00.000Z. Call night_medic_checkpoint " +
      "(recover expired leases, re-scout SonarQube, status, report). Then, if claimable " +
      "tickets remain and budget allows, call night_medic_run_one exactly once to dispatch the next " +
      "ticket. Summarize what the tools returned; cite counts and cost from evidence only."
  );
  assert.equal(
    dispatchOrder(8, "2026-12-21T09:00:00.000Z", true),
    RESUME_RECOVER_PREFIX +
      "Dispatch round 8. Deadline 2026-12-21T09:00:00.000Z. Call night_medic_status, then " +
      "night_medic_run_one exactly once (Tirion fixes; merge only via tests+gate inside run_one), " +
      "then night_medic_status again. If run_one reports no claimable tickets or budget exhausted, " +
      "say so plainly. Summarize ticket outcome and counts from tool evidence only."
  );
  assert.match(RESUME_RECOVER_PREFIX, /recovered first/i);
});

test("dispatchOrder renders round and deadline", () => {
  assert.equal(
    dispatchOrder(7, "2026-12-21T08:00:00.000Z"),
    "Dispatch round 7. Deadline 2026-12-21T08:00:00.000Z. Call night_medic_status, then " +
      "night_medic_run_one exactly once (Tirion fixes; merge only via tests+gate inside run_one), " +
      "then night_medic_status again. If run_one reports no claimable tickets or budget exhausted, " +
      "say so plainly. Summarize ticket outcome and counts from tool evidence only."
  );
});

test("final and control orders preserve the dispatcher contract", () => {
  assert.equal(
    stopOrder(),
    "An operator requested a graceful stop (logs/STOP). Call night_medic_checkpoint " +
      "(recover, scout, status, report), then summarize fixed/failed/escalated/outstanding " +
      "and recorded cost vs budget from tool evidence only. Do not dispatch new tickets."
  );
  assert.equal(
    deadlineOrder(),
    "The shift deadline has passed. Call night_medic_checkpoint once (recover, scout, status, " +
      "report), then summarize fixed/failed/escalated/outstanding and recorded cost vs budget " +
      "from tool evidence only. Do not dispatch new tickets."
  );
  assert.equal(
    budgetOrder(),
    "The budget fuse is exhausted. Call night_medic_report and summarize the shift from tool " +
      "evidence. Do not dispatch new tickets."
  );
  assert.equal(
    retryOrder(),
    "The queue is empty but failed tickets exist. Call night_medic_retry_failed once, then " +
      "night_medic_status, and dispatch one ticket with night_medic_run_one if any reopened."
  );
  assert.equal(
    queueDrainedOrder(),
    "No claimable tickets remain. Call night_medic_checkpoint, then write the final shift " +
      "summary from tool evidence (fixed/failed/escalated/outstanding/cost)."
  );
  assert.equal(
    stalledOrder(),
    "Dispatch has stalled for 3 rounds. Call night_medic_checkpoint and summarize the stall " +
      "and current counts from tool evidence for the human. Do not dispatch more tickets."
  );
});
