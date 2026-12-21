# Changelog

All notable changes to Night Medic will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Unit test coverage for the CLI surface, docs, resilience and Omega tools.
- Night pool expanded to 110 tickets with findings waves for a drained queue.
- Target coverage, regression and dependency fixes for the overnight fixer,
  Sonar gate, ledger, budget, reports and Omega dispatch.

## [0.1.0] - 2026-12-18

### Added

- Initial remediation loop: scout code smells from SonarQube Cloud or a local
  fixture, lease tickets in a SQLite ledger, run a headless Tirion fixer on a
  `fix/<id>` branch, test, gate on the Sonar quality gate, merge when green and
  write a morning report (`night_medic/`).
- Sample target project with a deliberate mutable-default smell (NM-1) and bare
  `except` smell (NM-2) to demo and test the loop.
- Budget fuse: agent spend is capped by `NM_BUDGET_CNY` with a per-call reserve
  (`NM_TICKET_RESERVE_CNY`) that fails closed on invalid values.
- Kill-9 crash-recovery drill (`scripts/kill9_drill.sh`) proving lease expiry
  recovery and branch reuse after a worker is killed mid-agent.
- SonarCloud CI workflow and `sonar-project.properties`.
- Omega agent project and dispatch runner (`omega-agent/`) driving overnight
  shifts through DeepSeek.
- Omega dispatch shift runner, checkpoint/retry tools, 38-ticket night pool and
  night-shift launcher + watchdog for kill-9 resume (`scripts/`).

[Unreleased]: https://github.com/foldedvoid/night-medic/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/foldedvoid/night-medic/releases/tag/v0.1.0
