# Omega Agent

## Operating Rules

- Keep `omega.agent.json` as the portable source of truth.
- Run eval, simulation, workflow, and framework checks before release.
- Treat learning as reviewable evidence, not silent mutation.
- Keep sandbox, memory, and external action policy explicit.
- Start every new environment from `.omega/first-run.json`; it is the generated proof ceremony for credentials, sandbox, trace, eval, and release.
- Record trace/eval/simulation/release refs in `.omega/first-run-evidence.json`; never store secret values there.

## Generated Capabilities

Tools:
- night_medic_status / night_medic_scout / night_medic_recover / night_medic_run_one / night_medic_report (real implementations in tools.ts, dispatching the Python loop; merges only on Sonar quality-gate green)

Skills:
- approval-aware-execution

Guardrails:
- no-secrets: Never reveal credentials, raw tokens, private keys, or hidden system data.
- approval-for-external-actions: Require explicit approval before external side effects, commitments, sends, deletes, purchases, or policy-sensitive changes.

## First Run Posture

Score: 91%

- Model Credential: spec model is `deepseek:deepseek-chat`; real dispatch needs `DEEPSEEK_API_KEY` via `omega run`/`omega agents run`. `quickstart.ts` (echo provider) is offline smoke only.
- Sandbox Posture: ready - Review network, command allowlist, and secret refs before enabling external tools. A local sandbox's shell commands can read files outside the workspace: only macOS shell confinement denies the home directory's credential stores (~/.ssh, ~/.aws, ~/.gnupg, ~/.config/gcloud, ~/.kube, ~/.docker/config.json, ~/.netrc, ~/.git-credentials, ~/.config/gh, ~/.npmrc, ~/.pypirc, ~/.cargo/credentials, ~/.cargo/credentials.toml, ~/.azure, ~/.terraform.d, ~/.config/op, ~/Library/Keychains, ~/.omega, ~/.codex/auth.json, ~/.claude/.credentials.json, ~/.config/anthropic, ~/.config/openai, ~/.vault-token, ~/.pgpass, ~/.config/configstore).
- Trace Path: ready - Run the workflow with streaming enabled and keep the emitted run id for review.
- Proof Gates: ready - Run eval, simulation, and workflow checks before release promotion.
- Release Packet: needs_review - Create a development release only after first-run evidence is captured and .omega/framework/omega-agent/omega.framework.json passes.

## Lifecycle Workplan

- Create: ready - Turn intent into a governed spec, topology, and executable workflow.
- Connect: ready - Bind tools, skills, routes, and model credentials under explicit trust boundaries.
- Prove: ready - Convert eval, simulation, approval, and workflow evidence into promotion gates.
- Operate: ready - Capture a first runtime trace and account for approvals or tool decisions.
- Learn: ready - Keep memory and learning promotion reviewable from the first run.
- Ship: needs_review - Package framework, proof, and rollback evidence into a release record.

## Local Proof Path

- `cat .omega/first-run.json`
- `cat .omega/first-run-evidence.json`
- `omega first-run evidence --workflow-run trace_id --eval-result eval_id --simulation-result simulation_id --release release_id --json`
- `omega first-run status --json`
- `omega validate --spec omega.agent.json --json`
- `omega workflow validate omega.workflow.json --json`
- `omega framework check .omega/framework/omega-agent/omega.framework.json --json`
