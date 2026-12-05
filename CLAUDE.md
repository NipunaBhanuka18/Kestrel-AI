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
- **Integrations / Protocols:** Model Context Protocol (MCP) for GitHub repo/PR traversal; E2B SDK (with Docker fallback) for isolated sandbox test execution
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
├── backend/
│   ├── app/
│   │   ├── api/              # FastAPI routes & SSE streaming endpoints
│   │   ├── agents/           # LangGraph nodes (context_agent, breaker_agent, verifier_agent, patch_agent)
│   │   ├── graph/            # State definitions, edges, and compiled LangGraph workflow
│   │   ├── tools/            # GitHub MCP client & Sandbox execution wrappers
│   │   ├── schemas/          # Pydantic v2 models for PRs, Findings, and Verification Proofs
│   │   └── core/             # Config, Langfuse setup, Supabase DB client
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
| 1 | GitHub MCP ingestion & AST context engine (+ pgvector semantic diff cache) |
| 2 | Adversarial breaker & sandbox execution loop (+ false-positive filtering) |
| 3 | Patch generation & human-in-the-loop (durable checkpoints, GitHub review posting) |
| 4 | Observability, golden-dataset evals (50+ PRs, precision/recall) & cloud deployment |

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
