# Kestrel Roadmap

> Phased execution plan. Each phase ends with a demonstrable capability and explicit exit criteria.
> Architecture details for every item live in [ARCHITECTURE.md](./ARCHITECTURE.md).
>
> **Maintainers:** tick a checkbox (`- [x]`) in the same change that completes the task, and update the
> status table when a phase's exit criteria are met.

## Status

| Phase | Theme | Status |
| --- | --- | --- |
| [0](#phase-0-foundation--scaffolding) | Foundation & scaffolding | ✅ Complete |
| [1](#phase-1-github-mcp-ingestion--ast-context-engine) | GitHub MCP ingestion & AST context engine | 🚧 In progress (core implemented) |
| [2](#phase-2-adversarial-breaker--sandbox-execution-loop) | Adversarial breaker & sandbox execution loop | 🚧 In progress (core implemented) |
| [2.5](#phase-25-regression-benchmark--precision-hardening) | Regression benchmark & precision hardening | 🚧 In progress (W2.5-01 harness done, live baseline pending) |
| [3](#phase-3-patch-generation--human-in-the-loop) | Patch generation & human-in-the-loop | 🔲 Planned (HITL core done early) |
| [4](#phase-4-observability-golden-dataset-evals--cloud-deployment) | Observability, golden-dataset evals & deployment | 🔲 Planned |

```mermaid
flowchart LR
    P0["Phase 0<br/>Foundation"] --> P1["Phase 1<br/>Context engine"]
    P1 --> P2["Phase 2<br/>Breaker + sandbox"]
    P2 --> P3["Phase 3<br/>Patches + HITL"]
    P3 --> P4["Phase 4<br/>Evals + deploy"]
    P2 -. "precision baseline" .-> P4
```

---

## Phase 0: Foundation & Scaffolding

**Goal:** a runnable, typed skeleton where the whole pipeline streams end to end with simulated agents.

- [x] Monorepo layout (`backend/`, `frontend/`), root `.gitignore`, `CLAUDE.md` architectural spec
- [x] `docker-compose.yml` with hot-reload FastAPI service and local Postgres + pgvector (config validated)
- [x] Backend on Python 3.12 managed by `uv`; settings via Pydantic `BaseSettings` with `SecretStr`, zero hardcoded keys
- [x] Pydantic v2 schemas: `PRInput`, `DiffContext`, `AdversarialTestCase`, `VerificationProof`, `BugFinding`, `PatchProposal`, `AgentEvent`, `ApprovalDecision`
- [x] Schema invariant: a `BugFinding` cannot be built from a passing test
- [x] LangGraph workflow: four agent nodes, conditional routing that skips patching when nothing is verified, compiled with a checkpointer
- [x] Stub `GitHubClient` and `SandboxRunner` protocols with deterministic simulated implementations
- [x] SSE streaming of every node transition: `POST /api/v1/analyze` and `GET /health`, CORS for `localhost:3000`
- [x] HITL interrupt + resume endpoint (`POST /api/v1/runs/{id}/approve`)
- [x] Langfuse and Supabase client factories (disabled when unconfigured)
- [x] Next.js 15 App Router + TypeScript + Tailwind v4 + shadcn/ui, dark developer theme
- [x] `PRInputBar`, `AgentPipelineVisualizer`, `VerifiedProofCard`, `useAgentStream` SSE hook, offline demo mode
- [x] Backend tests (health, compilation, routing, SSE stream, HITL resume); mypy clean; frontend `tsc`, lint, and build clean
- [x] Documentation: README, ARCHITECTURE, ROADMAP

**Exit criteria (met):** `uv run pytest` passes, `npm run build` passes, and a PR URL produces a live stream that
pauses for approval and resumes to completion.

---

## Phase 1: GitHub MCP Ingestion & AST Context Engine

**Goal:** `ContextAgent` produces a real, token-budgeted `DiffContext` for any public PR.

**Ingestion**
- [x] MCP-shaped GitHub tools (`get_pull_request`, `get_pull_request_files`, `get_file_contents`, `get_repository_tree`) with typed results, executed directly over GitHub REST v3 via `httpx`
- [ ] Live MCP server session transport (connect, list tools) behind the same tool interface
- [x] Fetch PR metadata, changed files, and unified patches; paginate large PRs; handle renames and binary files
- [x] Fetch full file contents at `head_sha` (and `base_sha` opt-in) with safe base64 decoding; skip binary and > 250 KB files
- [x] Rate-limit handling (secondary limits, `Retry-After`), retries with backoff, typed errors surfaced as `error` events
- [x] Optional `GITHUB_TOKEN` authentication with clean unauthenticated fallback for public repos
- [ ] GitHub App authentication with least-privilege, short-lived installation tokens

**Context engine**
- [x] Unified-diff hunk parsing to exact HEAD-side changed line ranges
- [x] Python AST analysis: map changed lines to the innermost function, method, or class
- [x] JS/TS structural symbol extraction (functions, arrow/function-expression constants, classes, methods)
- [ ] JS/TS parsing via tree-sitter (replaces the heuristic scanner)
- [x] Related files from the repo tree: tests, imported modules, and content-verified callers (up to 5)
- [ ] Referenced-type resolution for modified symbols
- [x] Rank related context and cap it to a configurable character budget

**Memory**
- [x] Migration `001_init_kestrel.sql`: `pr_diff_cache` (with `vector(1536)` + HNSW index) and `audit_runs`, RLS enabled
- [x] Diff cache keyed by `(repo, PR, head_sha)`: in-memory TTL tier plus Supabase tier, degrading gracefully
- [ ] Semantic diff cache: generate embeddings and serve near-duplicate hits from pgvector
- [ ] Persist run metadata and events to `audit_runs`

**Exit criteria:** for 10 sampled public PRs, `DiffContext` contains every changed symbol and its direct callers
within budget; a second run on an unchanged PR is served from the cache.

**Progress:** cache reuse is covered by tests. Live ingestion has been verified on 2 public PRs
(`vercel/swr#4318`, TypeScript; `pallets/click#3921`, Python, 10 files) plus a not-found PR; the 10-PR sample
is still pending.

---

## Phase 2: Adversarial Breaker & Sandbox Execution Loop

**Goal:** real tests, real execution, only real failures surfaced.

**Breaker**
- [x] Gemini test generation with JSON-schema structured output, strict Pydantic validation, and Langfuse tracing
- [x] Prompt hardening: untrusted PR content delimited as data, never as instructions
- [ ] Prompt-injection evaluation cases in the golden suite
- [x] Output normalization: changed-file targets only, safe file names, canonical run commands, allow-listed setup commands
- [ ] Static pre-check: generated test parses and calls `target_symbol`
- [ ] Oracle labeling per test (crash / contract / invariant / behavioral)

**Sandbox**
- [x] `E2BSandboxRunner`: create microVM, upload repo snapshot at `head_sha` (no credentials in the VM), install deps, run, destroy in `finally`
- [x] Cut network egress after dependency install: tests run in a loopback-only network namespace with `no_new_privs`, verified by a probe per run (fail closed)
- [ ] Lockfile-only dependency installs through a registry allow-list proxy
- [ ] `DockerSandboxRunner` fallback: `--network none`, read-only rootfs, `--cap-drop ALL`, non-root, CPU/memory/PID limits, gVisor-ready
- [x] Per-test, per-setup, and per-VM timeouts; output size caps; timeouts recorded as *inconclusive*
- [x] Language runners: pytest (native tracebacks) and Node / tsx assert scripts (JS/TS)
- [ ] Jest/Vitest runners for repositories that require them

**False-positive filter** (see [ARCHITECTURE §4](./ARCHITECTURE.md#4-the-zero-false-positive-guarantee))
- [x] Failure classification: product-code failures (assertion / crash) vs. harness errors from traceback and stack parsing
- [ ] Semantic diff filter: failing frames must intersect changed hunks or the impact set
- [x] Differential execution on `base_sha` to separate regressions from pre-existing bugs
- [x] Determinism check: re-runs with a stable failure signature
- [ ] Bounded breaker refinement cycle for harness errors (`verifier → breaker`, max iterations in state)
- [x] Network failures under isolation classified as environmental, never as bugs

**Hardening (Phase 0–2 audit)**
- [x] Run lifecycle: checkpoints deleted on completion, failure, or disconnect; paused runs expire after a TTL
- [x] Bounded concurrency (`MAX_CONCURRENT_RUNS`, HTTP 429) and duplicate-approval protection (HTTP 409)
- [x] Client disconnect mid-run kills the sandbox and releases resources immediately
- [x] Analyzer survives pathological input (`RecursionError`); breaker prompt bounds the symbol list
- [x] Frontend: streams that end without a terminal event surface as errors; optimistic approvals revert on failure

**Exit criteria:** on a seed set of 10 PRs with known bugs and 10 clean PRs, zero findings on clean PRs and at
least one verified finding on a majority of buggy PRs, each with a reproducible failing proof.

**Progress:** the full pipeline runs live (real GitHub → Gemini → E2B). On `pallets/click#3921` (a clean
refactor), Gemini proposed one hypothesis, the sandbox disproved it, and the run correctly reported 0 bugs with
the patch stage skipped. The 10 + 10 benchmark set is now frozen as `kestrel-regression-v1` (12 + 8, see
Phase 2.5).

---

## Phase 2.5: Regression Benchmark & Precision Hardening

**Goal:** an honest, reproducible measurement of the pipeline on real PRs *before* any detection logic changes,
so every later change is judged against a fixed baseline. Details: [ARCHITECTURE §7.4](./ARCHITECTURE.md#74-regression-benchmark-baseline-phase-25), [`benchmarks/README.md`](../benchmarks/README.md).

**W2.5-01: Reproducible regression benchmark baseline**
- [x] Benchmark manifest schema (`benchmarks/schema.py`): case id, repo, PR, `base_sha` / `head_sha`, expected verdict, target symbol, defect category, description, evidence links, optional `local_fixture_dir`
- [x] Frozen dataset `benchmarks/manifest_github.json` (`kestrel-regression-v1`): 20 real Python PRs (12 regressions confirmed by upstream fixes, 8 clean) across tenacity, rich, click, attrs, jinja, werkzeug, and filelock. Every SHA was checked against the GitHub API
- [x] Runner `scripts/run_benchmark.py` (`--manifest`, `--output-dir`, `--tag`, `--case-id`, `--limit`, `--dry-run`): runs the unmodified pipeline, detects SHA drift, and writes `<tag>.json` + `<tag>.md`
- [x] Metrics: precision, recall, F1, FPR, inconclusive rate, symbol localization, median latency, total/mean cost (zero-division safe)
- [x] Harness unit tests (`backend/tests/test_benchmark_harness.py`): schema, scoring edge cases, mocked-pipeline runs, and the real adapter against offline fakes
- [x] Offline, reproducible local suite `benchmarks/manifest.json` (`kestrel-local-v1`): 20 local git PR fixtures (12 regressions across null_boundary, off_by_one, type_coercion, exception_handling, state_invariant; 8 clean refactors) built by `scripts/build_benchmark_fixtures.py` with deterministic SHAs. Every label is checked by a hidden oracle on BASE and HEAD
- [x] Local fixtures run through the unmodified graph via `LocalGitClient` (no GitHub calls), and `--dry-run` checks fixture wiring and target-symbol resolution offline. Unit tests cover SHA reproducibility, label oracles, the local client, and an end-to-end adapter run
- [x] Transient-error retries (`--retries`, `--retry-backoff`): only provider errors (503/429/UNAVAILABLE) are re-run, verdicts never are, and attempts are recorded in each case's trace
- [x] Resumable runs (`--resume`): the artifact is flushed after every case. A run that hits the LLM quota (429 after all retries) saves its progress and exits 0, and `--resume` keeps finished rows, re-runs provider-error rows and pending cases, refuses an artifact from a different manifest, and recomputes the metrics
- [x] Live single-case GitHub trace recorded: `benchmarks/results/trace_github_pr001` (`jd/tenacity#679`, TP, symbol localized, 66.6 s, $0.041, `gemini-3.6-flash`)
- [ ] Full live `baseline_local` run (20/20 cases of `kestrel-local-v1`) recorded in `benchmarks/results/`
- [ ] Full live `baseline_main` run (20/20 cases of `kestrel-regression-v1`) recorded in `benchmarks/results/`

**Progress:** the harness, both frozen datasets, and the offline local suite are done and tested. The live
baselines are **not yet measured**:

- **`baseline_local` (`kestrel-local-v1`): pending.** No live result exists yet. The Gemini API key is on the free
  tier (20 requests per day per model). On 2026-12-08 `gemini-3.6-flash` and `gemini-3.5-flash` had used up that
  quota, and `gemini-3.7-flash` / `gemini-3.8-flash` returned 503 (overloaded). The run will be finished
  incrementally across quota resets with
  `python scripts/run_benchmark.py --tag baseline_local --resume`.
- **`baseline_main` (`kestrel-regression-v1`): partial, 8 of 20 cases** (Kestrel `d803554`, `gemini-3.6-flash`).
  TP = 4, FP = 0, TN = 0, FN = 0, INCONCLUSIVE = 4: three Gemini 503 errors (PR-001, PR-006, PR-007) and one
  with no decisive execution (PR-002). Over those 8 cases: precision 100% (4/4), recall 50% (4/8), symbol
  localization 75% (3/4 TP), median latency 72.4 s, total cost $0.25. These numbers cover an incomplete run with
  no clean cases yet, so they are **not** a baseline. `--manifest benchmarks/manifest_github.json --tag
  baseline_main --resume` re-runs the three 503 rows and the 12 cases never started.

---

## Phase 3: Patch Generation & Human-in-the-Loop

**Goal:** every verified bug comes with a proven fix that a human can post in one click.

**Patches**
- [ ] LLM minimal-diff generation constrained to implicated hunks
- [ ] Patch re-verification cycle (`patch → verifier`): repro test passes and existing suite stays green
- [ ] Reject patches over a size threshold or touching files outside the impact set

**Human-in-the-loop**
- [x] `interrupt()` approval gate in a dedicated node; resume via `Command(resume=ApprovalDecision)`
- [x] Partial approval (`patch_ids`) with per-patch `posted` / `rejected` status
- [ ] Durable checkpoints with `AsyncPostgresSaver` (paused runs survive restarts and scale-out)
- [ ] Runs decoupled from the HTTP connection (background execution, SSE reconnect via `Last-Event-ID`)
- [ ] Authenticated approvals: only users with write access to the repo can approve

**GitHub output**
- [ ] Post a PR review with `suggestion` blocks, the reproduction test, and the sandbox trace
- [ ] Idempotent posting (no duplicate comments on retry)
- [ ] Webhook trigger on `pull_request` `opened`/`synchronize`, plus a GitHub Check Run summary

**Frontend**
- [ ] Audit History page backed by the run audit log
- [ ] Per-run deep links and replay of stored event streams

**Exit criteria:** a buggy demo PR receives a posted review whose suggested patch, when applied, turns the
reproduction test green, and the pause survives a backend restart.

---

## Phase 4: Observability, Golden-Dataset Evals & Cloud Deployment

**Goal:** measured, monitored, and publicly deployed.

**Observability**
- [ ] Langfuse trace per run, span per node, generation per LLM call (tokens, cost, latency)
- [ ] Human approve/reject decisions recorded as Langfuse scores
- [ ] Cost and latency budgets with alerts

**Evaluation** (see [ARCHITECTURE §7](./ARCHITECTURE.md#7-evaluation-methodology))
- [ ] Golden dataset: 50+ public PRs (reverted / later-fixed positives plus clean negatives), pinned by SHA
- [ ] Pytest harness asserting pipeline invariants per golden PR
- [ ] DeepEval metrics: hypothesis faithfulness, patch minimality, description correctness
- [ ] Precision / recall / false-findings-per-clean-PR report published per release
- [ ] CI gate: fail on precision regression

**Deployment**
- [ ] Frontend on Vercel
- [ ] Backend on Railway or Render (container, health checks, autoscaling)
- [ ] Supabase production project (Postgres + pgvector, migrations in CI)
- [ ] Secrets in platform secret stores; E2B production API key; GitHub App published
- [ ] CI/CD: lint, typecheck, tests, evals, and deploy on `main`

**Exit criteria:** precision ≥ 0.95 on the golden dataset, published benchmark report, and a public deployment
that analyzes any public PR end to end.
