import assert from "node:assert/strict";
import { test } from "node:test";

import {
  budgetExhausted,
  ENV_ALLOWLIST,
  parseBalanceCny,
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

test("parseBalanceCny reads the CNY total balance", () => {
  assert.equal(parseBalanceCny({ balance_infos: [
    { currency: "USD", total_balance: "1.00" },
    { currency: "CNY", total_balance: "45.53" } ] }), 45.53);
  assert.equal(parseBalanceCny({ balance_infos: [] }), null);
  assert.equal(parseBalanceCny(null), null);
});
