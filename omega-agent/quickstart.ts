import { EchoModelProvider, OmegaRuntime, ProviderRegistry, SkillRegistry, ToolRegistry, type AgentSpec } from "@future-agi/omega-core";
import agentJson from "./omega.agent.json" with { type: "json" };
import { nightMedicTools } from "./tools.js";
import { scaffoldSkills } from "./skills.js";

// OFFLINE SMOKE ONLY. This SDK entrypoint registers the echo provider, so it
// can prove the spec/tools/skills wiring loads and runs without credentials
// or network -- it does NOT dispatch a real night shift (echo never decides
// to call the tools). Real scheduling goes through the Omega CLI with the
// spec's model (deepseek:deepseek-chat) and a real key, e.g.:
//   DEEPSEEK_API_KEY=... omega run --spec omega.agent.json --input "<shift order>"
//   DEEPSEEK_API_KEY=... omega agents run ...
// The model is overridden to "echo" here precisely because that is the only
// provider this smoke registers; the spec on disk stays deepseek:deepseek-chat.
const agent = { ...(agentJson as AgentSpec), model: "echo" } as AgentSpec;
const providers = new ProviderRegistry().register(new EchoModelProvider());
const tools = new ToolRegistry();
for (const tool of nightMedicTools) {
  tools.register(tool);
}
// Fail loudly if the registered tools drift from the spec's declared tools list.
// This keeps the offline smoke proving the checkpoint/retry wiring stays in sync.
const registeredToolNames = tools.list().map((t) => t.name).sort();
const specToolNames = [...(agent.tools ?? [])].sort();
const missingTools = specToolNames.filter((name) => !registeredToolNames.includes(name));
const extraTools = registeredToolNames.filter((name) => !specToolNames.includes(name));
if (missingTools.length > 0 || extraTools.length > 0) {
  throw new Error(
    `Tool wiring drift: omega.agent.json declares [${specToolNames.join(", ")}] ` +
      `but registered tools are [${registeredToolNames.join(", ")}] ` +
      `(missing: ${missingTools.join(", ") || "none"}; extra: ${extraTools.join(", ") || "none"})`
  );
}
// The spec's skills are registered too: a spec that declares a skill nothing registers is blocked
// by the agent contract, so the generated app must supply every capability its own spec names.
const skills = new SkillRegistry();
for (const skill of scaffoldSkills) {
  skills.register(skill);
}
const runtime = new OmegaRuntime({ providers, tools, skills });

// The real night-shift order the dispatcher receives in production.
const SHIFT_ORDER =
  "Run tonight's Night Medic shift. First call night_medic_recover to recover " +
  "lease-expired tickets, then night_medic_scout to pull fresh SonarQube issues " +
  "into the ledger. Then loop: call night_medic_status, and while claimable " +
  "tickets remain and the budget fuse has not refused, call night_medic_run_one " +
  "to dispatch one ticket at a time (Tirion fixes; merges happen only inside " +
  "run_one after tests and the SonarQube quality gate pass -- never merge " +
  "anything yourself). Stop when no tickets are claimable, the budget fuse " +
  "refuses, or the shift deadline passes. Finish with night_medic_report and " +
  "summarize fixed/failed/escalated/cost from tool evidence only; escalated " +
  "tickets stay for the human.";

const output = await runtime.run(agent, {
  input: SHIFT_ORDER,
  sessionId: "init-session",
  userId: "local-user",
  workspaceId: "local-workspace"
});

console.log(output.content);
console.error("Smoke only (echo provider): no real dispatch happened. Real shift: DEEPSEEK_API_KEY=... omega run --spec omega.agent.json (model deepseek:deepseek-chat).");
