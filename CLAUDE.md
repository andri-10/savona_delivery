@AGENTS.md

## Claude Code specifics
- Project skills live in `.claude/skills/`; load the one that matches the work before starting:
  - `backend-module`: new or changed backend module
  - `domain-events`: outbox, event bus, workers
  - `robot-integration`: robot gateway, fake robot, telemetry, mission validation
  - `planner-integration`: orchestrator, planner adapters, KPIs
  - `frontend-feature`: React pages, generated client, SSE, map
  - `verify-milestone`: end-of-phase checks
- Subagents in `.claude/agents/`:
  - `robot-safety-reviewer`: run it after any change under `app/adapters/robots/`, `app/workers/`, or `app/modules/planning/`
  - `e2e-verifier`: run it at the end of each phase
- Track the work with the task list and keep `docs/PROGRESS.md` in sync.
