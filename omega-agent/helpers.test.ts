import assert from "node:assert/strict";
import { test } from "node:test";

import {
  budgetExhausted,
  ENV_ALLOWLIST,
  parseBalanceCny,
  parseLedgerStatus,
  STDERR_MAX_CHARS,
  STDOUT_MAX_CHARS,
  subprocessEnv,
  truncateOutput
} from "./helpers.js";

test("subprocessEnv keeps allowlisted, proxy and NM_ variables", () => {
  const env = subprocessEnv({
    PATH: "/usr/bin",
    HOME: "/tmp/home",
    HTTPS_PROXY: "http://proxy:8080",
    https_proxy: "http://proxy:8080",
    NM_BUDGET_CNY: "28",
    NM_EMPTY: "",
    AWS_SECRET_ACCESS_KEY: "do-not-leak",
    UNRELATED: "drop-me"
  });

  assert.deepEqual(env, {
    PATH: "/usr/bin",
    HOME: "/tmp/home",
    HTTPS_PROXY: "http://proxy:8080",
    https_proxy: "http://proxy:8080",
    NM_BUDGET_CNY: "28",
    NM_EMPTY: ""
  });
});

test("subprocessEnv skips undefined values and exposes the allowlist", () => {
  const env = subprocessEnv({ PATH: "/bin", UNSET: undefined });
  assert.deepEqual(env, { PATH: "/bin" });
  assert.ok(ENV_ALLOWLIST.includes("TIRION_CMD"));
  assert.ok(ENV_ALLOWLIST.includes("HTTP_PROXY"));
});

test("truncateOutput trims and keeps the tail up to the limit", () => {
  assert.equal(truncateOutput("  hello  ", 10), "hello");
  assert.equal(truncateOutput("abcdefghij", 4), "ghij");
  assert.equal(truncateOutput(undefined, 10), "");
  assert.equal(truncateOutput("  ", 10), "");
  assert.equal(truncateOutput("abc", 0), "");
  assert.equal(truncateOutput("abc", -1), "");
});

test("tool output limits match the Omega tool contract", () => {
  assert.equal(STDOUT_MAX_CHARS, 4000);
  assert.equal(STDERR_MAX_CHARS, 1000);
  assert.equal(truncateOutput("x".repeat(5000), STDOUT_MAX_CHARS).length, 4000);
  assert.equal(truncateOutput("x".repeat(1500), STDERR_MAX_CHARS).length, 1000);
});

test("budgetExhausted fires when affordable calls hit zero below cap", () => {
  assert.equal(budgetExhausted({ open: 2, spent: 27.99, cap: 28, affordableCalls: 0 }), true);
  assert.equal(budgetExhausted({ open: 2, spent: 27.99, cap: 28, affordableCalls: 1 }), false);
  assert.equal(budgetExhausted({ open: 0, spent: 27.99, cap: 28, affordableCalls: 0 }), false);
  assert.equal(budgetExhausted({ open: 0, spent: 28, cap: 28, affordableCalls: 0 }), true);
});

test("parseLedgerStatus parses counts, cost and affordable calls", () => {
  const stdout = [
    "open: 3",
    "claimed: 1",
    "done: 12",
    "failed: 2",
    "escalated: 1",
    "cost: ¥27.99 / ¥28.00",
    "affordable calls: 0"
  ].join("\n");
  assert.deepEqual(parseLedgerStatus(stdout, 18), {
    open: 3,
    claimed: 1,
    done: 12,
    failed: 2,
    escalated: 1,
    spent: 27.99,
    cap: 28,
    affordableCalls: 0
  });
});

test("parseLedgerStatus falls back when cost is missing", () => {
  const stdout = "open: 1\nclaimed: 0\ndone: 0\nfailed: 0\nescalated: 0\naffordable calls: 5";
  assert.deepEqual(parseLedgerStatus(stdout, 18), {
    open: 1,
    claimed: 0,
    done: 0,
    failed: 0,
    escalated: 0,
    spent: 0,
    cap: 18,
    affordableCalls: 5
  });
});

test("parseLedgerStatus keeps affordableCalls zero", () => {
  const stdout = "open: 2\nclaimed: 0\ndone: 4\nfailed: 0\nescalated: 0\ncost: ¥27.99 / ¥28\naffordable calls: 0";
  const status = parseLedgerStatus(stdout, 18);
  assert.equal(status.affordableCalls, 0);
  assert.equal(status.spent, 27.99);
  assert.equal(status.cap, 28);
});

test("parseBalanceCny reads the CNY total balance", () => {
  assert.equal(parseBalanceCny({ balance_infos: [
    { currency: "USD", total_balance: "1.00" },
    { currency: "CNY", total_balance: "45.53" } ] }), 45.53);
  assert.equal(parseBalanceCny({ balance_infos: [] }), null);
  assert.equal(parseBalanceCny(null), null);
});
