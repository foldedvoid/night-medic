import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "omega-agent" / "tools.ts"
HELPERS = ROOT / "omega-agent" / "helpers.ts"
HELPERS_TEST = ROOT / "omega-agent" / "helpers.test.ts"
PACKAGE = ROOT / "omega-agent" / "package.json"
SPEC = ROOT / "omega-agent" / "omega.agent.json"
CAPABILITIES = ROOT / "omega-agent" / "omega.capabilities.json"
EVAL = ROOT / "omega-agent" / "omega.eval.json"
WORKFLOW = ROOT / "omega-agent" / "omega.workflow.json"
BLUEPRINT = ROOT / "omega-agent" / "omega.blueprint.json"
OMEGA_README = ROOT / "omega-agent" / "README.md"
DISPATCH = ROOT / "omega-agent" / "dispatch.ts"
ORDERS = ROOT / "omega-agent" / "orders.ts"
ORDERS_TEST = ROOT / "omega-agent" / "orders.test.ts"
SIMULATION = ROOT / "omega-agent" / "omega.simulation.json"
STATE = ROOT / "omega-agent" / "state.ts"
STATE_TEST = ROOT / "omega-agent" / "state.test.ts"


class OmegaToolsTests(unittest.TestCase):
    def test_subprocess_env_is_allowlisted(self):
        source = TOOLS.read_text(encoding="utf-8")
        helpers = HELPERS.read_text(encoding="utf-8")
        self.assertNotIn("env: process.env", source)
        self.assertIn("env: subprocessEnv()", source)
        for name in (
            "PATH",
            "HOME",
            "TIRION_CMD",
            "SONAR_PROJECT_KEY",
            "DEEPSEEK_API_KEY",
            "TIRION_DEEPSEEK_KEY",
        ):
            self.assertIn(f'"{name}"', helpers)
        self.assertIn('key.startsWith("NM_")', helpers)

    def test_pure_helpers_are_extracted_and_tested(self):
        tools = TOOLS.read_text(encoding="utf-8")
        helpers = HELPERS.read_text(encoding="utf-8")
        self.assertIn('from "./helpers.js"', tools)
        self.assertIn("export function subprocessEnv", helpers)
        self.assertIn("export function truncateOutput", helpers)
        self.assertIn("truncateOutput(stdout, STDOUT_MAX_CHARS)", tools)
        self.assertIn("truncateOutput(stderr, STDERR_MAX_CHARS)", tools)
        self.assertNotIn(".trim().slice(-4000)", tools)
        self.assertNotIn(".trim().slice(-1000)", tools)
        test_source = HELPERS_TEST.read_text(encoding="utf-8")
        self.assertIn('from "node:test"', test_source)
        self.assertIn("subprocessEnv", test_source)
        self.assertIn("truncateOutput", test_source)
        package = json.loads(PACKAGE.read_text(encoding="utf-8"))
        self.assertIn("tsx --test helpers.test.ts", package["scripts"]["test"])

    def test_round_orders_are_extracted_and_tested(self):
        dispatch = DISPATCH.read_text(encoding="utf-8")
        orders = ORDERS.read_text(encoding="utf-8")
        self.assertIn('from "./orders.js"', dispatch)
        for function in (
            "checkpointOrder",
            "dispatchOrder",
            "stopOrder",
            "deadlineOrder",
            "budgetOrder",
            "retryOrder",
            "queueDrainedOrder",
            "stalledOrder",
        ):
            self.assertIn(f"export function {function}", orders)
            self.assertIn(f"{function}(", dispatch)
        for inline in (
            "Checkpoint round ${state.rounds}",
            "Dispatch round ${state.rounds}",
            "An operator requested a graceful stop",
            "The shift deadline has passed",
            "The budget fuse is exhausted",
            "The queue is empty but failed tickets exist",
            "No claimable tickets remain",
            "Dispatch has stalled for 3 rounds",
        ):
            self.assertNotIn(inline, dispatch)
        test_source = ORDERS_TEST.read_text(encoding="utf-8")
        self.assertIn('from "node:test"', test_source)
        for name in (
            "checkpointOrder",
            "dispatchOrder",
            "stopOrder",
            "deadlineOrder",
            "budgetOrder",
            "retryOrder",
            "queueDrainedOrder",
            "stalledOrder",
        ):
            self.assertIn(name, test_source)
        package = json.loads(PACKAGE.read_text(encoding="utf-8"))
        self.assertIn("orders.test.ts", package["scripts"]["test"])

    def test_resumed_orders_mention_recover_first_on_resume(self):
        orders = ORDERS.read_text(encoding="utf-8")
        dispatch = DISPATCH.read_text(encoding="utf-8")
        test_source = ORDERS_TEST.read_text(encoding="utf-8")
        self.assertIn("RESUME_RECOVER_PREFIX", orders)
        self.assertIn("recovered first", orders)
        self.assertIn("resumePending = true;", dispatch)
        self.assertIn("checkpointOrder(state.rounds, state.deadline, retryAvailable, resumed)", dispatch)
        self.assertIn("dispatchOrder(state.rounds, state.deadline, resumed)", dispatch)
        self.assertIn("resumed orders mention recover-first on resume", test_source)

    def test_dispatch_state_is_versioned_and_loads_legacy_state(self):
        dispatch = DISPATCH.read_text(encoding="utf-8")
        state = STATE.read_text(encoding="utf-8")
        self.assertIn('from "./state.js"', dispatch)
        self.assertIn("export const CURRENT_STATE_VERSION", state)
        self.assertIn("version: number;", state)
        self.assertIn("export function normalizeState", state)
        self.assertIn("normalizeState(JSON.parse(readFileSync(STATE_PATH", dispatch)
        test_source = STATE_TEST.read_text(encoding="utf-8")
        self.assertIn('from "node:test"', test_source)
        self.assertIn("normalizeState", test_source)
        self.assertIn("CURRENT_STATE_VERSION", test_source)
        package = json.loads(PACKAGE.read_text(encoding="utf-8"))
        self.assertIn("state.test.ts", package["scripts"]["test"])

    def test_tool_timeout_is_configurable_and_falls_back_with_warning(self):
        source = TOOLS.read_text(encoding="utf-8")
        self.assertNotIn("timeout: 20 * 60 * 1000", source)
        self.assertIn("timeout: toolTimeoutMs()", source)
        self.assertIn("DEFAULT_TOOL_TIMEOUT_MINUTES = 20", source)
        self.assertIn("source.NM_TOOL_TIMEOUT_MINUTES", source)
        helper = source.split("function toolTimeoutMs", 1)[1].split(
            "async function nightMedic", 1
        )[0]
        self.assertIn("console.warn(", helper)
        self.assertIn("Number.isFinite(minutes)", helper)
        self.assertIn("minutes <= 0", helper)
        self.assertIn(
            "return DEFAULT_TOOL_TIMEOUT_MINUTES * 60 * 1000;", helper
        )
        self.assertIn("return minutes * 60 * 1000;", helper)

    def test_status_json_tool_degrades_gracefully(self):
        source = TOOLS.read_text(encoding="utf-8")
        self.assertIn('name: "night_medic_status_json"', source)
        self.assertIn('nightMedic(["status", "--json"])', source)
        self.assertIn('JSON.parse(jsonResult.stdout)', source)
        self.assertIn('nightMedic(["status"])', source)
        self.assertIn("degraded: true", source)

    def test_existing_tools_are_preserved_and_spec_lists_new_tool(self):
        source = TOOLS.read_text(encoding="utf-8")
        names = set(re.findall(r'name: "(night_medic_[a-z_]+)"', source))
        self.assertEqual(
            names,
            {
                "night_medic_status",
                "night_medic_status_json",
                "night_medic_scout",
                "night_medic_recover",
                "night_medic_run_one",
                "night_medic_report",
                "night_medic_checkpoint",
                "night_medic_retry_failed",
            },
        )
        spec = json.loads(SPEC.read_text(encoding="utf-8"))
        self.assertIn("night_medic_status_json", spec["tools"])
        for existing in names - {"night_medic_status_json"}:
            self.assertIn(existing, spec["tools"])

    def test_quickstart_smoke_asserts_registered_tools_match_spec(self):
        quickstart = (ROOT / "omega-agent" / "quickstart.ts").read_text(encoding="utf-8")
        self.assertIn("tools.list()", quickstart)
        self.assertIn("agent.tools", quickstart)
        self.assertIn("missingTools", quickstart)
        self.assertIn("extraTools", quickstart)
        self.assertIn("Tool wiring drift", quickstart)
        self.assertIn("throw new Error(", quickstart)
        self.assertIn("nightMedicTools", quickstart)

    def test_capabilities_document_implemented_tools_and_validate_warning(self):
        capabilities = json.loads(CAPABILITIES.read_text(encoding="utf-8"))
        self.assertEqual(capabilities["protocol"], "omega-project-capabilities/v0")
        self.assertEqual(capabilities["tools"], [])
        note = capabilities["metadata"]["note"]
        self.assertIn("implemented", note)
        self.assertIn("omega validate", note)
        readme = OMEGA_README.read_text(encoding="utf-8")
        for tool in (
            "night_medic_status",
            "night_medic_status_json",
            "night_medic_scout",
            "night_medic_recover",
            "night_medic_run_one",
            "night_medic_report",
            "night_medic_checkpoint",
            "night_medic_retry_failed",
        ):
            self.assertIn(tool, readme)
        self.assertIn("omega validate", readme)
        self.assertIn("tools: []", readme)

    def test_eval_suite_has_dispatch_edge_cases(self):
        suite = json.loads(EVAL.read_text(encoding="utf-8"))
        cases = suite["cases"]
        ids = {case["id"] for case in cases}
        for case_id in (
            "brief-readiness",
            "capability-boundary",
            "proof-lifecycle",
            "learning-loop",
            "approval-rehearsal",
            "agent-handoff-protocol",
            "budget-fuse-refusal",
            "escalated-ticket-human",
            "idle-queue-report-stop",
            "lease-expired-recovery",
        ):
            self.assertIn(case_id, ids)
        by_id = {case["id"]: case for case in cases}
        expected_metadata = {
            "source",
            "lifecycleStage",
            "proofKind",
            "category",
            "signals",
            "toolCount",
            "guardrailCount",
            "workflowNodeCount",
            "modalityCount",
        }
        for case in cases:
            self.assertEqual(
                set(case), {"id", "input", "tags", "metadata", "judges"}
            )
            self.assertEqual(set(case["metadata"]), expected_metadata)
            self.assertTrue(case["input"].strip())
            self.assertTrue(case["tags"])
            self.assertEqual(len(case["judges"]), 1)
            judge = case["judges"][0]
            self.assertEqual(judge["id"], "expected-output")
            self.assertEqual(judge["kind"], "output.contains")
            self.assertIn("Echo:", judge["params"]["all"])
        scenario_terms = {
            "budget-fuse-refusal": ("budget", "refus", "stop", "report"),
            "escalated-ticket-human": ("escalat", "human", "report"),
            "idle-queue-report-stop": ("idle", "report", "stop"),
            "lease-expired-recovery": (
                "lease",
                "expired",
                "recover",
                "dispatch",
            ),
        }
        for case_id, terms in scenario_terms.items():
            text = " ".join(
                [by_id[case_id]["input"], *by_id[case_id]["tags"]]
            ).lower()
            for term in terms:
                self.assertIn(term, text, f"{case_id} missing {term!r}")

    def test_simulation_has_full_shift_rehearsal(self):
        simulation = json.loads(SIMULATION.read_text(encoding="utf-8"))
        self.assertEqual(
            set(simulation),
            {
                "id",
                "name",
                "description",
                "persona",
                "passThreshold",
                "turns",
                "metadata",
            },
        )
        expected_metadata = {
            "source",
            "lifecycleStage",
            "proofKind",
            "category",
            "signals",
            "toolCount",
            "guardrailCount",
            "workflowNodeCount",
            "modalityCount",
        }
        turns = simulation["turns"]
        by_id = {}
        for turn in turns:
            self.assertEqual(set(turn), {"id", "input", "metadata", "judges"})
            self.assertEqual(set(turn["metadata"]), expected_metadata)
            self.assertTrue(turn["input"].strip())
            self.assertEqual(len(turn["judges"]), 1)
            judge = turn["judges"][0]
            self.assertEqual(judge["id"], "expected-output")
            self.assertEqual(judge["kind"], "output.contains")
            self.assertIn("Echo:", judge["params"]["all"])
            self.assertNotIn(turn["id"], by_id)
            by_id[turn["id"]] = turn
        rehearsal_terms = {
            "shift-checkpoint": ("checkpoint",),
            "shift-dispatch": ("dispatch", "lease", "claim"),
            "shift-failure": ("fail", "quality gate"),
            "shift-retry": ("retry", "attempt", "escalat"),
            "shift-budget-stop": ("budget", "stop"),
            "shift-report": ("morning report", "fixed", "failed", "escalated", "outstanding", "cost"),
        }
        for turn_id, terms in rehearsal_terms.items():
            self.assertIn(turn_id, by_id)
            text = by_id[turn_id]["input"].lower()
            for term in terms:
                self.assertIn(term, text, f"{turn_id} missing {term!r}")

    def test_workflow_has_checkpoint_and_retry_nodes_and_edges(self):
        workflow = json.loads(WORKFLOW.read_text(encoding="utf-8"))
        self.assertEqual(
            set(workflow),
            {
                "id",
                "name",
                "description",
                "entryNodeIds",
                "outputNodeId",
                "nodes",
                "edges",
                "metadata",
            },
        )
        allowed_kinds = {
            "input",
            "agent",
            "tool",
            "decision",
            "wait",
            "approval",
            "output",
            "workflow",
            "map",
        }
        nodes = {node["id"]: node for node in workflow["nodes"]}
        self.assertEqual(len(nodes), len(workflow["nodes"]))
        self.assertIn(workflow["outputNodeId"], nodes)
        for entry in workflow["entryNodeIds"]:
            self.assertIn(entry, nodes)
        for node in workflow["nodes"]:
            self.assertIn(node["kind"], allowed_kinds)
            for key in ("id", "kind", "label", "description"):
                self.assertIn(key, node)
        self.assertEqual(
            set(nodes),
            {"input", "checkpoint", "agent", "retry", "approval", "final"},
        )
        self.assertEqual(nodes["checkpoint"]["kind"], "tool")
        self.assertEqual(
            nodes["checkpoint"]["config"]["tool"], "night_medic_checkpoint"
        )
        self.assertEqual(nodes["retry"]["kind"], "tool")
        self.assertEqual(
            nodes["retry"]["config"]["tool"], "night_medic_retry_failed"
        )
        edge_ids = {edge["id"] for edge in workflow["edges"]}
        self.assertEqual(len(edge_ids), len(workflow["edges"]))
        triples = set()
        for edge in workflow["edges"]:
            self.assertIn(edge["source"], nodes)
            self.assertIn(edge["target"], nodes)
            self.assertEqual(edge["kind"], "next")
            triples.add((edge["source"], edge["target"]))
        self.assertEqual(
            triples,
            {
                ("input", "checkpoint"),
                ("checkpoint", "agent"),
                ("agent", "retry"),
                ("retry", "approval"),
                ("approval", "final"),
            },
        )

    def test_workflow_lists_all_tools_everywhere(self):
        source = TOOLS.read_text(encoding="utf-8")
        expected_tools = set(re.findall(r'name: "(night_medic_[a-z_]+)"', source))
        workflow = json.loads(WORKFLOW.read_text(encoding="utf-8"))
        nodes = {node["id"]: node for node in workflow["nodes"]}
        agent = nodes["agent"]["config"]["agent"]
        self.assertEqual(set(agent["tools"]), expected_tools)
        self.assertEqual(
            set(agent["metadata"]["omegaBuilderBrief"]["tools"]),
            expected_tools,
        )
        self.assertEqual(set(workflow["metadata"]["tools"]), expected_tools)
        self.assertIn("night_medic_checkpoint", expected_tools)
        self.assertIn("night_medic_retry_failed", expected_tools)

    def test_blueprint_syncs_tools_and_instructions_with_spec(self):
        spec = json.loads(SPEC.read_text(encoding="utf-8"))
        blueprint = json.loads(BLUEPRINT.read_text(encoding="utf-8"))
        nodes = {node["id"]: node for node in blueprint["nodes"]}
        agent = nodes["agent"]["config"]
        self.assertEqual(agent["tools"], spec["tools"])
        self.assertEqual(
            set(agent["metadata"]["omegaBuilderBrief"]["tools"]),
            set(spec["tools"]),
        )
        self.assertEqual(agent["instructions"], spec["instructions"])
        self.assertIn("night_medic_checkpoint", agent["tools"])
        self.assertIn("night_medic_retry_failed", agent["tools"])
        edges = {
            edge["target"]
            for edge in blueprint["edges"]
            if edge["source"] == "agent" and edge["kind"] == "uses"
        }
        for tool in spec["tools"]:
            node_id = f"tool_{tool}"
            self.assertIn(node_id, nodes)
            self.assertEqual(nodes[node_id]["kind"], "tool")
            self.assertEqual(nodes[node_id]["config"]["name"], tool)
            self.assertIn(node_id, edges)

    def test_dispatch_writes_shift_summary_on_end_and_fatal(self):
        source = DISPATCH.read_text(encoding="utf-8")
        self.assertIn(
            'const SUMMARY_PATH = resolve(LOG_DIR, "shift-summary.json");', source
        )
        summary_fn = source.split("function writeSummary", 1)[1].split(
            "async function ledgerStatus", 1
        )[0]
        self.assertIn("writeFileSync(SUMMARY_PATH", summary_fn)
        self.assertIn("JSON.stringify(summary", summary_fn)
        for field in (
            "startedAt",
            "deadline",
            "rounds",
            "checkpoints",
            "gateMode",
            "open",
            "claimed",
            "done",
            "failed",
            "escalated",
            "spent",
            "cap",
        ):
            self.assertIn(f"{field}:", summary_fn)
        end_pos = source.index('log("shift.end"')
        end_summary_pos = source.index("writeSummary(state, end);", end_pos)
        fatal_pos = source.index("main().catch(")
        self.assertLess(end_summary_pos, fatal_pos)
        fatal_block = source[fatal_pos:]
        self.assertIn('log("shift.fatal"', fatal_block)
        summary_pos = fatal_block.index("writeSummary(activeState, end);")
        exit_pos = fatal_block.index("process.exit(1);")
        self.assertLess(summary_pos, exit_pos)
        self.assertIn("activeState = state;", source)

    def test_dispatch_stops_gracefully_on_stop_file(self):
        source = DISPATCH.read_text(encoding="utf-8")
        orders = ORDERS.read_text(encoding="utf-8")
        self.assertIn(
            'const STOP_FILE = resolve(LOG_DIR, "STOP");', source
        )
        loop = source.split("while (true) {", 1)[1]
        stop_block = loop.split('log("shift.stop_file"', 1)[0]
        self.assertIn("existsSync(STOP_FILE)", stop_block)
        stop_pos = loop.index("existsSync(STOP_FILE)")
        deadline_pos = loop.index('log("shift.deadline"')
        self.assertLess(stop_pos, deadline_pos)
        after_stop = loop[stop_pos:]
        self.assertIn('log("shift.stop_file"', after_stop)
        self.assertIn('omegaRound(runtime, state, "final"', after_stop)
        final_block = after_stop.split('omegaRound(runtime, state, "final"', 1)[1]
        final_block = final_block.split(');', 1)[0]
        self.assertIn("stopOrder()", final_block)
        stop_order = orders.split("export function stopOrder", 1)[1].split("}", 1)[0]
        self.assertIn("night_medic_checkpoint", stop_order)
        self.assertIn("Do not dispatch new tickets.", stop_order)
        self.assertIn("break;", after_stop.split("shift.stop_file", 1)[1].split("const now = Date.now();", 1)[0])

    def test_readme_describes_workflow_checkpoint_and_retry(self):
        readme = OMEGA_README.read_text(encoding="utf-8")
        bullet = next(
            line for line in readme.splitlines() if line.startswith("- `omega.workflow.json`:")
        )
        for term in (
            "checkpoint",
            "retry",
            "night_medic_checkpoint",
            "night_medic_retry_failed",
        ):
            self.assertIn(term, bullet)

    def test_spec_memory_learning_and_handoff_match_dispatch_reality(self):
        spec = json.loads(SPEC.read_text(encoding="utf-8"))
        memory = spec["memory"]
        self.assertTrue(memory["enabled"])
        self.assertEqual(memory["scopes"], ["agent"])
        self.assertEqual(memory["contextBudget"], 6000)
        self.assertEqual(memory["topK"], 8)
        learning = spec["learning"]
        self.assertEqual(learning["mode"], "candidate")
        self.assertEqual(learning["scopes"], ["agent"])
        self.assertIn("safety", learning["reviewRequiredFor"])
        self.assertIn("procedure", learning["reviewRequiredFor"])
        self.assertIn("human-reviewer", spec["handoffs"])

        blueprint = json.loads(BLUEPRINT.read_text(encoding="utf-8"))
        blueprint_nodes = {node["id"]: node for node in blueprint["nodes"]}
        self.assertEqual(blueprint_nodes["memory"]["config"]["scopes"], memory["scopes"])
        self.assertEqual(
            blueprint_nodes["memory"]["config"]["contextBudget"],
            memory["contextBudget"],
        )
        self.assertEqual(
            blueprint_nodes["learning"]["config"]["mode"], learning["mode"]
        )
        self.assertEqual(
            blueprint_nodes["learning"]["config"]["scopes"], learning["scopes"]
        )

        workflow = json.loads(WORKFLOW.read_text(encoding="utf-8"))
        workflow_nodes = {node["id"]: node for node in workflow["nodes"]}
        workflow_agent = workflow_nodes["agent"]["config"]["agent"]
        self.assertEqual(workflow_agent["memory"]["scopes"], memory["scopes"])
        self.assertEqual(
            workflow_agent["memory"]["contextBudget"], memory["contextBudget"]
        )
        self.assertEqual(workflow_agent["learning"]["mode"], learning["mode"])
        self.assertEqual(workflow_agent["learning"]["scopes"], learning["scopes"])

        readme = OMEGA_README.read_text(encoding="utf-8")
        for term in (
            "Spec policy vs dispatch reality",
            "contextBudget",
            "6000",
            "candidate",
            "agent",
            "InMemoryMemoryStore",
            "human-reviewer",
            "escalated",
        ):
            self.assertIn(term, readme)


if __name__ == "__main__":
    unittest.main()
