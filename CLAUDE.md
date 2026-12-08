# CLAUDE.md — Kestrel Architectural Specification

This file is the source of truth for architecture and engineering rules in this repository.
All code changes must comply with it.

## Product Vision

Kestrel is an AI-native DevTools platform that **eliminates false-positive AI code reviews**.
A multi-agent LangGraph pipeline analyzes GitHub Pull Requests, generates adversarial edge-case
tests, executes them inside isolated sandboxes, and only surfaces **deterministically verified
bugs** with reproduction proofs and minimal fix patches.

## Tech Stack

- **Backend:** Python 3.12+, FastAPI (async + Server-Sent Events for real-time agent streaming)
- **Agent Orchestration:** LangGraph (stateful graph with cycles, checkpointing, and Human-in-the-Loop interrupts)
- **Structured Outputs:** Pydantic v2 — all inter-agent state and tool outputs must be strictly typed
- **LLM Engine:** Google Gemini (1M+ token context) via `langchain-google-genai` is the primary engine; default model `gemini-3.6-flash` (`GEMINI_MODEL`), key in `GEMINI_API_KEY` (or `GOOGLE_API_KEY`). Agents depend on the provider-agnostic `BreakerLLM` protocol, never on Gemini directly.
- **Integrations / Protocols:** Model Context Protocol (MCP) for GitHub repo/PR traversal; **E2B Cloud MicroVMs** as the primary sandbox runtime for isolated test execution (Docker fallback planned). Never simulate verification results.
- **Database & Memory:** PostgreSQL + pgvector (via Supabase) for LangGraph state persistence, PR audit logs, and semantic diff caching
- **Observability:** Langfuse SDK — every LLM call, token cost, and agent node latency must be traced
- **Frontend:** Next.js 15 (App Router), TypeScript, Tailwind CSS, Shadcn UI, Lucide Icons

## Monorepo Directory Structure

```text
kestrel-ai/
├── CLAUDE.md
├── README.md
├── docs/
│   ├── ARCHITECTURE.md       # Deep technical blueprint
│   └── ROADMAP.md            # Phased milestones (keep checkboxes current)
├── docker-compose.yml
├── .gitignore
├── benchmarks/               # Frozen regression benchmark manifest, harness, and results (Phase 2.5)
├── scripts/                  # run_benchmark.py CLI, build_benchmark_fixtures.py (local fixtures)
├── backend/
│   ├── app/
│   │   ├── api/              # FastAPI routes & SSE streaming endpoints
│   │   ├── agents/           # LangGraph nodes (context_agent, breaker_agent, verifier_agent, patch_agent)
│   │   ├── graph/            # State definitions, edges, and compiled LangGraph workflow
│   │   ├── tools/            # GitHub MCP client & Sandbox execution wrappers
│   │   ├── schemas/          # Pydantic v2 models for PRs, Findings, and Verification Proofs
│   │   └── core/             # Config, Langfuse setup, Supabase DB client
│   ├── migrations/           # Postgres + pgvector SQL migrations (applied in order)
│   ├── tests/                # Golden dataset evaluation scripts (DeepEval / Pytest)
│   └── pyproject.toml
└── frontend/
    ├── src/
    │   ├── app/              # Next.js App Router pages (Landing, Live PR Analyzer, Audit History)
    │   ├── components/       # PRInputBar, AgentPipelineVisualizer, VerifiedProofCard
    │   └── lib/              # SSE stream hooks & API clients
    └── package.json
```

## Multi-Agent State Machine Rules

1. **ContextAgent** — Fetches PR diff, metadata, and surrounding file context via GitHub API/MCP.
2. **BreakerAgent** — Generates concrete, runnable test cases targeting edge cases, null states,
   type mismatches, and logic flaws.
3. **SandboxVerifierNode** — Executes generated tests against the PR branch in an isolated sandbox.
   **Rule: Discard any finding where the test passes. Only failed tests proceed as verified bugs.**
4. **PatchAgent** — Generates a minimal, clean git diff patch to fix verified bugs and **pauses for
   Human-in-the-Loop approval** before posting to GitHub.

Routing: if the verifier produces zero verified bugs, the graph skips PatchAgent and ends.

## Coding & Engineering Standards

- **Never hardcode API keys.** Use Pydantic `BaseSettings` reading from `.env`.
- **All backend I/O must be async** (GitHub API, LLM calls, sandbox execution).
- **Never execute PR code or generated tests outside the verified network-isolation wrapper** (`isolate_command` in `backend/app/tools/sandbox_runner.py`). If the isolation probe cannot prove egress, DNS, and `sudo` are blocked, fail closed: report an error and never run the code with network access.
- **Stream every LangGraph node transition via SSE** so the frontend displays live agent reasoning.
- All inter-agent state and tool outputs are Pydantic v2 models — no untyped dicts crossing agent boundaries.
- Every LLM call and node must be traced through Langfuse once real LLM logic lands.

## Documentation & Milestones

- **[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)**: node contracts, the zero-false-positive filter pipeline,
  sandbox security model, streaming/observability design, and evaluation methodology. Read the relevant section
  before changing an agent, schema, tool, or the graph. If a change alters a contract described there, update the
  doc in the same change, and keep its **Implemented** vs **Target** labels accurate.
- **[`docs/ROADMAP.md`](docs/ROADMAP.md)**: the phased milestone plan. **When you complete a roadmap task, tick its
  checkbox (`- [ ]` → `- [x]`) in the same change.** When a phase's exit criteria are met, update the status table
  in `docs/ROADMAP.md` and the roadmap table in `README.md` so all three files agree. Only tick a box when the work
  is implemented and verified (tests pass), not when it is stubbed.

Milestone phases (canonical definitions live in `docs/ROADMAP.md`):

| Phase | Theme |
| --- | --- |
| 0 | Foundation & scaffolding (complete) |
| 1 | GitHub MCP ingestion & AST context engine (+ pgvector semantic diff cache) (in progress, core implemented) |
| 2 | Adversarial breaker & sandbox execution loop (+ false-positive filtering) (in progress, core implemented) |
| 2.5 | Reproducible regression benchmark & precision hardening (`benchmarks/`) (in progress, W2.5-01 harness done, live baseline pending) |
| 3 | Patch generation & human-in-the-loop (durable checkpoints, GitHub review posting) (planned, HITL core done early) |
| 4 | Observability, golden-dataset evals (50+ PRs, precision/recall) & cloud deployment (planned) |

## Git & Pull Request Workflow

These rules are mandatory for every task in this repository.

1. **No co-author attribution.** Never add `Co-Authored-By:` trailers (or any other AI attribution) to commit
   messages. Every commit is authored solely by the repository owner, `NipunaBhanuka18`, using the local git
   identity. Do not pass `--author` or change `user.name` / `user.email`.
   **Never include AI attribution footers (such as "Generated with Claude Code") in PR titles or PR descriptions
   either**, and none in PR comments or review text.
2. **Never push directly to `main`.** `main` changes only through pull requests merged by the owner. Never commit
   on `main`, push to `main`, force-push `main`, or merge into `main` locally.
3. **One feature branch per unit of work.** For every new feature, fix, roadmap phase, or docs change, start from
   an up-to-date `main` and create a descriptive branch:
   ```bash
   git switch main && git pull --ff-only origin main
   git switch -c <type>/<short-description>
   ```
   Branch prefixes follow Conventional Commit types: `feat/`, `fix/`, `chore/`, `docs/`, `refactor/`, `test/`,
   `ci/`. Examples: `feat/phase-1-github-ingestion`, `fix/sse-reconnect`, `docs/architecture-sandbox-model`.
4. **Conventional commits.** Commit messages use `<type>(<optional scope>): <imperative summary>`, e.g.
   `feat(agents): add LLM-backed breaker agent`. Keep commits focused; run the relevant checks
   (`uv run pytest`, `npx tsc --noEmit`, `npm run lint`, `npm run build`) before committing.
5. **Open a PR, then stop.** Push the branch (`git push -u origin <branch>`) and open a pull request against
   `main` with `gh pr create --base main`. The PR body must contain:
   - a **Summary** of what changed and why,
   - a **Checklist** of the changes and verification steps (tests/typecheck/build results),
   - links to any `docs/ROADMAP.md` tasks it completes,
   - and **no** AI attribution footer (see rule 1).

   Then **stop**: report the PR URL and let the owner review and merge it on GitHub. Never merge, approve, or
   enable auto-merge on a PR yourself.

## Common Commands

```bash
# Backend
cd backend
uv sync
uv run uvicorn app.main:app --reload --port 8000
uv run pytest

# Frontend
cd frontend
npm install
npm run dev          # http://localhost:3000
npm run build

# Full stack (backend + Postgres/pgvector)
docker compose up --build
```
