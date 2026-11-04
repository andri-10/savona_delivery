# Savona Campus Robot Delivery — agent starter kit

This folder is the **starting content of the repository**. Copy it to where the project will live, initialise git, run the setup script, then start the AI agent with the prompt.

```bash
cp -r agent-kit ~/Projects/savona-delivery
cd ~/Projects/savona-delivery
git init && git add . && git commit -m "chore: agent starter kit"
./scripts/setup_zorin.sh --with-claude
```
Then open a **new terminal** (and log out/in once if Docker says permission denied), `cd` into the project, run `claude`, and paste **Prompt A** from [AGENT_PROMPT.md](AGENT_PROMPT.md).

## What's inside
| Path | Purpose |
|---|---|
| `AGENT_PROMPT.md` | Master prompt, continue prompt, per-phase starters, real-robot session prompt |
| `AGENTS.md` | Rules, commands and conventions for any coding agent (Claude Code, Codex, Cursor…) |
| `CLAUDE.md` | Claude Code entry point (imports AGENTS.md, lists skills and subagents) |
| `docs/context/` | Project brief, paper/planner, robots (API + safety), meeting Q&A, decisions, blockers |
| `docs/IMPLEMENTATION_OUTLINE.md` | Data model, API per role, events, integrations, 8-week plan |
| `docs/PROGRESS.md` | Phase checklist the agent keeps up to date |
| `docs/source/` | Original PDFs (git-ignored: the Tactile manuals are proprietary) + raw meeting answers |
| `.claude/skills/` | `backend-module`, `domain-events`, `robot-integration` (+4 sub-guides), `planner-integration` (+2 sub-guides), `frontend-feature`, `verify-milestone` |
| `.claude/agents/` | `robot-safety-reviewer`, `e2e-verifier` subagents |
| `.claude/settings.json` | Pre-approved safe commands; blocks reading `.env` and `git push` |
| `backend/pyproject.toml`, `fake-robot/pyproject.toml`, `frontend/package.json` | Dependency manifests, so setup installs everything up front |
| `.env.example` | Every config variable with comments |
| `scripts/setup_zorin.sh` | Installs all tools and project dependencies on Zorin OS 17/18 |

## Setup script options
```
./scripts/setup_zorin.sh            # everything except Claude Code
  --with-claude                     # also install Claude Code CLI
  --no-docker | --no-node | --no-python
  --deps-only                       # tools already installed: just uv sync / pnpm install / docker pulls
  -y                                # no confirmation prompt
```
It installs:
- base build tools, `git`, `jq`, PostgreSQL client and `poppler-utils` (pdftotext)
- **uv** + Python 3.12
- **nvm** + Node.js 24 LTS + **pnpm**
- **Docker Engine + Compose plugin** from Docker's official repository

When run inside the project, it also:
- creates `.env` with generated secrets
- runs `uv sync` (backend, fake-robot) and `pnpm install` (frontend)
- pre-pulls the Docker images

## Working as two people
- Backend developer: set `TRACK = backend` in Prompt A.
- Frontend developer: set `TRACK = frontend`. The frontend uses the generated OpenAPI client, so pull the latest backend and run `pnpm gen:api` when endpoints change.
- Both: `docs/PROGRESS.md` is the shared status. Commit it with the code.

## Before week 5 (real robots)
Fill in `TACTILE_TOKEN_*`, robot IPs/namespaces in `backend/config/robots.yaml`, and ask about blockers B1–B9 (`docs/context/06-open-questions.md`). Use the "Real-robot session" prompt in `AGENT_PROMPT.md`, and only with someone next to the robot.
