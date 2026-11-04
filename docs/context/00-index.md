# Context index

Read these before writing code. They are short on purpose; the PDFs in `docs/source/` are the originals.

| File | What it answers |
|---|---|
| [01-project-brief.md](01-project-brief.md) | What the app must do: the official requirements, users, interfaces, notification events |
| [02-planning-algorithm.md](02-planning-algorithm.md) | The ITSC2026 event-triggered planner (the "backbone"): triggers, inputs, steps, Savona parameters |
| [03-robots.md](03-robots.md) | Tactile Robots TR3 / TR4: hardware, REST API, cloud API, rosbridge, mission rules, safety |
| [04-meeting-qa.md](04-meeting-qa.md) | The 29 questions asked to the professor and the answers, with how each was resolved |
| [05-decisions.md](05-decisions.md) | Architecture and technical decisions already made (do not re-open them) |
| [06-open-questions.md](06-open-questions.md) | Blockers that are still unknown and how code must behave until they are resolved |
| [../IMPLEMENTATION_OUTLINE.md](../IMPLEMENTATION_OUTLINE.md) | Data model, REST API per role, events, integrations, milestones |
| [../PROGRESS.md](../PROGRESS.md) | What is done; update it at the end of every phase |

## Order of authority
When two sources disagree, the higher one wins:

1. **Project brief** (`project_brief.pdf`): what must be built.
2. **Tactile Robots manuals** (`TR3_developer_manual_Rev3.pdf`, `TR3_installation_manual_Rev1.pdf`, `TR4_installation_manual_Rev1.pdf`): how the robots really work. Everything in the manuals may be used.
3. **Decisions** (`05-decisions.md`) and the implementation outline.
4. **Meeting answers** (`04-meeting-qa.md`): written down live; the professor did not know every robot detail. Example: the answers say "no WebSocket", but the developer manual documents rosbridge on port 9090, so rosbridge is allowed.
5. **Paper** (`ITSC2026_planner_paper.pdf`): describes the algorithm and simulation values. Where it disagrees with a manual about the hardware (for example TR4 capacity), the manual wins.

## People
- **Silvia Siri**: professor, project supervisor.
- **Marco Tessore, Alessandro Bozzi**: paper authors; the planner is implemented by a PhD student in Python (separate service, not our code).
- **Team**: one backend developer (Python/FastAPI, background in Java/Spring Boot) and one frontend developer (React/TypeScript, works with AI coding agents).

## Source files (`docs/source/`)
The manuals are Italian. To search them: `pdftotext -layout docs/source/<file>.pdf - | less`.
The Tactile manuals are proprietary ("divulgazione vietata"). They are git-ignored; keep the repository private and never publish them.
