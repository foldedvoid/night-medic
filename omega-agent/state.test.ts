import assert from "node:assert/strict";
import { test } from "node:test";

import { CURRENT_STATE_VERSION, normalizeState, type StateDefaults } from "./state.js";

const defaults: StateDefaults = {
  startedAt: "2026-12-21T00:00:00.000Z",
  deadline: "2026-12-21T06:00:00.000Z",
  gateMode: "sonar",
  lastCheckpointAt: "1970-01-01T00:00:00.000Z"
};

test("normalizeState fills defaults for empty state", () => {
  assert.deepEqual(normalizeState({}, defaults), {
    version: CURRENT_STATE_VERSION,
    startedAt: defaults.startedAt,
    deadline: defaults.deadline,
    rounds: 0,
    checkpoints: 0,
    retryUsed: false,
    gateMode: defaults.gateMode,
    lastCheckpointAt: defaults.lastCheckpointAt
  });
});

test("normalizeState upgrades legacy state without version or newer fields", () => {
  const legacy = {
    startedAt: "2026-12-20T23:00:00.000Z",
    deadline: "2026-12-21T05:00:00.000Z",
    rounds: 4,
    checkpoints: 1,
    retryUsed: true,
    gateMode: "tests-only",
    lastCheckpointAt: "2026-12-21T01:00:00.000Z"
  };
  const normalized = normalizeState(legacy, defaults);
  assert.deepEqual(normalized, {
    ...legacy,
    version: CURRENT_STATE_VERSION
  });
  assert.equal("findingsUsed" in normalized, false);
});

test("normalizeState preserves valid current state fields", () => {
  const current = {
    version: CURRENT_STATE_VERSION,
    startedAt: "2026-12-20T23:00:00.000Z",
    deadline: "2026-12-21T05:00:00.000Z",
    rounds: 7,
    checkpoints: 2,
    retryUsed: false,
    findingsUsed: 3,
    gateMode: "sonar-tokenless",
    lastCheckpointAt: "2026-12-21T02:00:00.000Z",
    ended: true
  };
  assert.deepEqual(normalizeState(current, defaults), current);
});

test("normalizeState tolerates corrupt field types", () => {
  const normalized = normalizeState(
    {
      version: "old",
      rounds: -5,
      checkpoints: "two",
      retryUsed: "yes",
      findingsUsed: "many",
      gateMode: 42,
      ended: "no"
    },
    defaults
  );
  assert.equal(normalized.version, CURRENT_STATE_VERSION);
  assert.equal(normalized.rounds, 0);
  assert.equal(normalized.checkpoints, 0);
  assert.equal(normalized.retryUsed, false);
  assert.equal(normalized.findingsUsed, undefined);
  assert.equal(normalized.gateMode, defaults.gateMode);
  assert.equal(normalized.ended, undefined);
});
