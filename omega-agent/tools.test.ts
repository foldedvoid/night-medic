import assert from "node:assert/strict";
import { test } from "node:test";

import type { JsonObject } from "@future-agi/omega-core";
import {
  DEFAULT_TOOL_TIMEOUT_MINUTES,
  nightMedicCommand,
  nightMedicTools,
  parseStatusJson,
  toolTimeoutMs
} from "./tools.js";

const EXPECTED_TOOLS = [
  "night_medic_status",
  "night_medic_status_json",
  "night_medic_scout",
  "night_medic_recover",
  "night_medic_run_one",
  "night_medic_report",
  "night_medic_checkpoint",
  "night_medic_retry_failed"
];

test("toolTimeoutMs uses the default and accepts positive minutes", () => {
  assert.equal(
    toolTimeoutMs({}),
    DEFAULT_TOOL_TIMEOUT_MINUTES * 60 * 1000
  );
  assert.equal(toolTimeoutMs({ NM_TOOL_TIMEOUT_MINUTES: "7" }), 7 * 60 * 1000);
  assert.equal(toolTimeoutMs({ NM_TOOL_TIMEOUT_MINUTES: " 2.5 " }), 150000);
});

test("toolTimeoutMs falls back for invalid values", () => {
  for (const raw of ["", "   ", "0", "-3", "NaN", "soon"]) {
    assert.equal(
      toolTimeoutMs({ NM_TOOL_TIMEOUT_MINUTES: raw }),
      DEFAULT_TOOL_TIMEOUT_MINUTES * 60 * 1000,
      `raw=${JSON.stringify(raw)}`
    );
  }
});

test("nightMedicCommand wires the Python CLI module and args", () => {
  assert.deepEqual(nightMedicCommand(["status", "--json"]), [
    "-m",
    "night_medic.cli",
    "status",
    "--json"
  ]);
  assert.deepEqual(nightMedicCommand([]), ["-m", "night_medic.cli"]);
});

test("parseStatusJson accepts only object JSON from ok results", () => {
  assert.deepEqual(
    parseStatusJson({ ok: true, args: ["status", "--json"], stdout: '{"fixed":2}' }),
    { fixed: 2 }
  );
  for (const jsonResult of [
    { ok: false, stdout: '{"fixed":2}' },
    { ok: true, stdout: "fixed: 2" },
    { ok: true, stdout: "[1,2]" },
    { ok: true, stdout: "null" },
    { ok: true }
  ] as JsonObject[]) {
    assert.equal(parseStatusJson(jsonResult), null);
  }
});

test("nightMedicTools exposes the expected tool definitions and policies", () => {
  assert.deepEqual(
    nightMedicTools.map((definition) => definition.name),
    EXPECTED_TOOLS
  );

  const readOnly = new Set(["night_medic_status", "night_medic_status_json"]);
  for (const definition of nightMedicTools) {
    assert.equal(typeof definition.description, "string");
    assert.ok(definition.description.length > 0);
    assert.deepEqual(definition.inputSchema, {
      type: "object",
      properties: {},
      additionalProperties: false
    });
    assert.equal(definition.annotations?.readOnly, readOnly.has(definition.name));
    assert.equal(definition.annotations?.destructive, false);
    assert.equal(
      definition.annotations?.risk,
      readOnly.has(definition.name) ? "low" : "medium"
    );
    assert.equal(typeof definition.execute, "function");
  }
});
