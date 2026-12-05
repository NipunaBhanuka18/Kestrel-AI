<div align="center">

# Kestrel-AI

### Deterministic, Zero-Hallucination PR Verification powered by Multi-Agent LangGraph & Sandboxed Execution

**Kestrel attacks your pull request, runs the attack in a sandbox, and only reports bugs it can prove.**

[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-async%20%2B%20SSE-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![LangGraph](https://img.shields.io/badge/LangGraph-stateful%20agents-1C3C3C?logo=langchain&logoColor=white)](https://langchain-ai.github.io/langgraph/)
[![MCP](https://img.shields.io/badge/MCP-Model%20Context%20Protocol-6E56CF)](https://modelcontextprotocol.io/)
[![Next.js 15](https://img.shields.io/badge/Next.js-15-000000?logo=nextdotjs&logoColor=white)](https://nextjs.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-22C55E)](./LICENSE)

[Architecture](./docs/ARCHITECTURE.md) · [Roadmap](./docs/ROADMAP.md) · [Quickstart](#quickstart) · [Engineering spec](./CLAUDE.md)

</div>

---

> [!NOTE]
> **Project status: Phase 0 complete, Phase 1 core implemented.** The context agent ingests **real GitHub
> pull requests** (metadata, diffs, file contents), resolves the modified functions and classes with static
> analysis, and gathers related tests, imports, and callers, with no API keys required for public repos. The
> breaker, verifier, and patch agents and the sandbox are still **simulated**; LLM test generation and E2B
> execution land in Phases 2–3. See the [Roadmap](./docs/ROADMAP.md).

## The problem

AI code reviewers generate opinions, not evidence. They flag edge cases that can't happen, invent APIs that
don't exist, and bury the one real regression under a dozen plausible-sounding comments. Developers learn to
skim them, and then the real bug ships anyway.

## The Kestrel solution

Kestrel replaces *"this might be a bug"* with *"here is the failing test."*

| | Typical LLM reviewer | **Kestrel** |
| --- | --- | --- |
| **Output** | Natural-language suspicions | Verified bugs with a runnable reproduction |
| **Evidence** | The model's confidence | A failing test, exit code, and stack trace from an isolated sandbox |
| **Hallucinated edge cases** | Reported to the developer | Discarded automatically: if the test passes, the finding dies |
| **Noise on clean PRs** | Comments on everything | Silent unless something actually breaks |
| **Fixes** | Prose suggestions | Minimal diff patch, re-verified, posted only after human approval |

**The proof loop:** *write an adversarial test* → *execute it in an isolated sandbox* → *surface only verified
failures.*

## System architecture

```mermaid
flowchart LR
    A["GitHub PR<br/>Webhook / URL"] --> B["Context & Impact Agent<br/>(GitHub MCP)"]
    B --> C["Adversarial<br/>Breaker Agent"]
    C --> D["Isolated Sandbox Verifier<br/>(E2B / Docker)"]
    D --> E{"Filter passing tests<br/>(zero noise)"}
    E -- "test passed:<br/>hypothesis rejected" --> X["Discarded"]
    E -- "test failed:<br/>bug verified" --> F["Patch Generator<br/>+ Human-in-the-Loop approval"]
    F --> G["SSE live stream<br/>& GitHub PR comment"]

    classDef agent fill:#1f1f24,stroke:#f5a524,color:#f5f5f5
    classDef gate fill:#1f1f24,stroke:#22c55e,color:#f5f5f5
    classDef drop fill:#1f1f24,stroke:#71717a,color:#a1a1aa,stroke-dasharray:4 3
    class B,C,D,F agent
    class E gate
    class X drop
```

| Stage | What it does | Contract |
| --- | --- | --- |
| **Context & Impact Agent** | Pulls the diff, metadata, and the changed symbols' callers and types through GitHub MCP. | `PRInput` → `DiffContext` |
| **Adversarial Breaker** | Writes concrete, runnable tests aimed at null states, type mismatches, boundary values, and logic flaws in the changed code. | `DiffContext` → `AdversarialTestCase[]` |
| **Sandbox Verifier** | Runs each test against the PR head in an ephemeral sandbox. **Passing tests are discarded.** Failures are classified, mapped to the diff, checked against the base branch, and re-run for determinism. | → `VerificationProof[]`, `BugFinding[]` |
| **Patch Generator** | Drafts a minimal fix per verified bug, then **pauses the graph** until a human approves. | `BugFinding[]` → `PatchProposal[]` |

Every node transition is streamed to the browser over Server-Sent Events, so you watch each agent reason in
real time. Deep dive: node contracts, the false-positive filter, and the sandbox security model are in
[**docs/ARCHITECTURE.md**](./docs/ARCHITECTURE.md).

## Core AI engineering pillars

**🔁 Stateful cyclic graphs & HITL checkpointing (LangGraph).**
The pipeline is a compiled `StateGraph` over one typed state model, with conditional routing (patching is skipped
when nothing is verified) and bounded refinement cycles. Approval is a LangGraph `interrupt()` in a dedicated node:
the run is checkpointed, the HTTP stream closes, and a later `POST /runs/{id}/approve` resumes it exactly where it
paused.

**🔌 Model Context Protocol for repository traversal.**
GitHub access goes through MCP, a standard tool interface, instead of ad-hoc API glue. Agents stay
provider-agnostic, and the same context layer can serve other code hosts.

**🧪 Isolated sandboxed execution for deterministic verification.**
PR code and generated tests run in ephemeral E2B microVMs (hardened Docker fallback) with no secrets, no network
during tests, and hard resource and time limits. An exit code and a stack trace are the only things that can turn a
hypothesis into a finding.

**📈 Observability & evaluation pipeline.**
Every LLM call, token, dollar, and node latency is traced in Langfuse. Precision and recall are benchmarked against a
golden dataset of 50+ real public PRs with DeepEval and Pytest, and a precision regression fails CI.

**🧱 Typed end to end.**
Pydantic v2 models at every boundary with `extra="forbid"`. Invalid states are unrepresentable: a `BugFinding`
cannot be constructed from a passing test.

## Tech stack

| Category | Technology | Role |
| --- | --- | --- |
| **Orchestration** | LangGraph · LangChain Core | Stateful multi-agent graph, checkpointing, interrupts |
| | Pydantic v2 | Typed state, structured LLM outputs, API contracts |
| | FastAPI · sse-starlette | Async API, Server-Sent Events streaming |
| **Execution & Protocol** | E2B (Docker fallback) | Ephemeral, isolated test execution |
| | Model Context Protocol | Standardized GitHub repo and PR traversal |
| | httpx | Async HTTP for GitHub REST fallback |
| **Memory & Observability** | Supabase (Postgres + pgvector) | Checkpoints, audit log, semantic diff cache |
| | Langfuse | Traces, token cost, latency, human-feedback scores |
| | DeepEval · Pytest | Golden-dataset benchmarks and regression tests |
| **Frontend** | Next.js 15 (App Router) · React 19 · TypeScript | Live PR analyzer UI |
| | Tailwind CSS v4 · shadcn/ui · Lucide | Dark, developer-first design system |

## Quickstart

**Prerequisites:** [uv](https://docs.astral.sh/uv/) (installs Python 3.12 automatically), Node.js 20+, and
optionally Docker.

**1. Configure environment**

```bash
git clone <your-fork-url> kestrel-ai && cd kestrel-ai
cp backend/.env.example backend/.env           # all keys optional; GITHUB_TOKEN raises the GitHub rate limit
cp frontend/.env.example frontend/.env.local   # NEXT_PUBLIC_API_URL=http://localhost:8000
```

**2. Start the backend** at http://localhost:8000 (interactive docs at `/docs`)

```bash
cd backend
uv sync
uv run uvicorn app.main:app --reload --port 8000
```

**3. Start the frontend** at http://localhost:3000

```bash
cd frontend
npm install
npm run dev
```

Paste a GitHub PR URL and click **Run Verification**, or click **Try a demo PR** to replay the pipeline entirely in
the browser.

**Or run with Docker Compose** (backend with hot reload + local Postgres/pgvector):

```bash
docker compose up --build
```

**Try the API directly:**

```bash
curl -N -X POST http://localhost:8000/api/v1/analyze \
  -H 'Content-Type: application/json' \
  -d '{"pr_url": "https://github.com/acme/api/pull/42"}'
```

| Method | Endpoint | Description |
| --- | --- | --- |
| `GET` | `/health` | Liveness check |
| `POST` | `/api/v1/analyze` | Body `{"pr_url": "..."}`. Streams `AgentEvent` JSON via SSE; run ID in the `X-Run-Id` header. |
| `POST` | `/api/v1/runs/{run_id}/approve` | Body `{"approved": true, "patch_ids": null}`. Resumes a paused run and streams the rest. |

**Run the checks:**

```bash
cd backend  && uv run pytest
cd frontend && npx tsc --noEmit && npm run lint && npm run build
```

## Repository layout

```text
kestrel-ai/
├── CLAUDE.md                  # Architectural spec & engineering rules
├── docs/
│   ├── ARCHITECTURE.md        # Deep technical blueprint
│   └── ROADMAP.md             # Phased milestones with checklists
├── docker-compose.yml         # Backend (hot reload) + Postgres/pgvector
├── backend/
│   ├── app/
│   │   ├── api/               # FastAPI routes & SSE endpoints
│   │   ├── agents/            # LangGraph nodes
│   │   ├── graph/             # State, workflow, stream runner
│   │   ├── tools/             # GitHub ingestion, AST impact analyzer, sandbox runner
│   │   ├── schemas/           # Pydantic v2 models
│   │   └── core/              # Settings, diff cache, Langfuse, Supabase
│   ├── migrations/            # Postgres + pgvector schema
│   └── tests/
└── frontend/src/
    ├── app/                   # App Router pages
    ├── components/            # PRInputBar, AgentPipelineVisualizer, VerifiedProofCard
    └── lib/                   # useAgentStream hook, SSE client, types
```

## Roadmap

| Phase | Milestone | Status |
| --- | --- | --- |
| **0** | Foundation & scaffolding: monorepo, typed schemas, LangGraph wiring, SSE streaming, dark-mode UI | ✅ Complete |
| **1** | GitHub MCP ingestion & AST context engine, semantic diff cache (pgvector) | 🚧 In progress (core implemented) |
| **2** | Adversarial breaker & sandbox execution loop, false-positive filtering | 🔲 Planned |
| **3** | Patch generation, durable HITL, one-click GitHub review posting | 🔲 Planned |
| **4** | Langfuse tracing, 50+ PR golden-dataset evals, cloud deployment | 🔲 Planned |

Full task breakdown and exit criteria: [**docs/ROADMAP.md**](./docs/ROADMAP.md).

## Contributing

Read [`CLAUDE.md`](./CLAUDE.md) first: it is the architectural contract for this repository (async-only I/O,
typed boundaries, no hardcoded secrets, every node streamed). When a change completes a roadmap task, tick its box
in [`docs/ROADMAP.md`](./docs/ROADMAP.md) in the same PR.

## License

[MIT](./LICENSE)
