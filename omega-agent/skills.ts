import { defineSkill } from "@future-agi/omega-core";

export const scaffoldSkills = [
  defineSkill({
    name: "approval-aware-execution",
    version: "1.0.0",
    description: "Night-shift dispatch policy: gate-green merges only, budget fuse, escalate to human.",
    instructions:
      "Recover expired leases first, scout SonarQube issues, then dispatch one ticket at a time. " +
      "A merge is allowed only when run_one reports tests and the SonarQube quality gate green; never bypass the gate. " +
      "Stop dispatching when the budget fuse refuses or no tickets are claimable. Escalated tickets stay for the human. " +
      "End the shift with the morning report and cite only tool evidence.",
    metadata: { source: "night-medic", preview: false }
  })
];
