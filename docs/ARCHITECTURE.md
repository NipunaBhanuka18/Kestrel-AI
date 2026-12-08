# Kestrel Architecture

> Deep technical blueprint for Kestrel's verification pipeline. For the product overview see the
> [README](../README.md); for delivery milestones see the [Roadmap](./ROADMAP.md).

**Reading this document:** every section separates **Implemented** (in the codebase today) from **Target**
(the design to build toward). **Phases 1 and 2 are implemented:** `ContextAgent` ingests real pull requests
from GitHub and builds impact context; `BreakerAgent` uses **Google Gemini** to write adversarial tests; the
`SandboxVerifierNode` executes them in **E2B Cloud MicroVMs** behind the zero-false-positive filter. The
`PatchAgent` still emits an explicit placeholder until Phase 3.

## Contents

1. [Design principles](#1-design-principles)
2. [System overview](#2-system-overview)
3. [State machine & node contracts](#3-state-machine--node-contracts)
4. [The zero-false-positive guarantee](#4-the-zero-false-positive-guarantee)
5. [Security & isolation model](#5-security--isolation-model)
6. [Streaming & observability](#6-streaming--observability)
7. [Evaluation methodology](#7-evaluation-methodology)
8. [Persistence](#8-persistence)
9. [Failure modes & error handling](#9-failure-modes--error-handling)

---

## 1. Design principles

| Principle | What it means in practice |
| --- | --- |
| **Execution is the source of truth** | An LLM may *propose* a bug. Only a sandbox execution can *confirm* one. No finding reaches a user without a failing run attached. |
| **Typed boundaries everywhere** | All inter-agent state and tool I/O are Pydantic v2 models. Invalid states (e.g. a "bug" backed by a passing test) are unrepresentable, not just discouraged. |
| **Untrusted by default** | PR code, generated tests, sandbox output, and PR text are all untrusted input — to the host *and* to downstream LLM prompts. |
| **Humans own side effects** | Kestrel never writes to GitHub without an explicit human decision captured by a graph interrupt. |
| **Everything observable** | Every node transition streams to the UI; every LLM call is traced with cost and latency. |

## 2. System overview

```mermaid
flowchart LR
    subgraph Client["Next.js 15 frontend"]
        UI["PRInputBar"] --> Hook["useAgentStream"]
        Hook --> Viz["AgentPipelineVisualizer"]
        Hook --> Cards["VerifiedProofCard"]
    end

    subgraph API["FastAPI backend"]
        Routes["routes.py<br/>POST /api/v1/analyze<br/>POST /api/v1/runs/:id/approve"]
        Runner["graph/runner.py<br/>graph stream to AgentEvent"]
        Graph["LangGraph<br/>compiled workflow"]
        Routes --> Runner --> Graph
    end

    subgraph External["External services"]
        GH["GitHub<br/>MCP / REST"]
        SBX["E2B sandbox<br/>Docker fallback"]
        LLM["Google Gemini<br/>(structured output)"]
        DB[("Supabase<br/>Postgres + pgvector")]
        LF["Langfuse"]
    end

    Hook -- "POST JSON" --> Routes
    Routes -- "SSE: AgentEvent JSON" --> Hook
    Graph --> GH
    Graph --> SBX
    Graph --> LLM
    Graph --> DB
    Graph -. traces .-> LF
```

| Component | Path | Responsibility |
| --- | --- | --- |
| API | [`backend/app/api/routes.py`](../backend/app/api/routes.py) | Validates input, allocates `run_id`, wraps the event stream in SSE. |
| Runner | [`backend/app/graph/runner.py`](../backend/app/graph/runner.py) | Drives the compiled graph and flattens its output into one ordered `AgentEvent` stream. Detects interrupts and emits terminal events. |
| Workflow | [`backend/app/graph/workflow.py`](../backend/app/graph/workflow.py) | Declares nodes, edges, conditional routing, and the checkpointer. |
| State | [`backend/app/graph/state.py`](../backend/app/graph/state.py) | `KestrelGraphState`: the single typed state object shared by all nodes. |
| Schemas | [`backend/app/schemas/`](../backend/app/schemas/) | `pr_schema.py`: every model that crosses an agent or network boundary. `github.py`: typed GitHub tool results. |
| GitHub ingestion | [`backend/app/tools/github_mcp.py`](../backend/app/tools/github_mcp.py) | MCP-shaped tools over the GitHub REST API: PR metadata, changed files, file contents, repo tree. Domain errors, retries, rate-limit handling. |
| Impact analyzer | [`backend/app/tools/ast_analyzer.py`](../backend/app/tools/ast_analyzer.py) | Diff hunks → changed lines → modified symbols (Python `ast`, JS/TS structural scan) → related tests, imports, and callers. |
| Diff cache | [`backend/app/core/cache.py`](../backend/app/core/cache.py) | Two-tier cache (in-memory TTL + Supabase) for `DiffContext`, keyed by head SHA. |
| LLM | [`backend/app/tools/llm.py`](../backend/app/tools/llm.py) | Provider-agnostic `BreakerLLM` protocol; Gemini implementation with JSON-schema structured output and Langfuse tracing. |
| Sandbox | [`backend/app/tools/sandbox_runner.py`](../backend/app/tools/sandbox_runner.py) | `E2BSandboxRunner`: one ephemeral E2B microVM per run, repo snapshot upload, HEAD and BASE workspaces, timeouts, guaranteed teardown. |
| Failure classifier | [`backend/app/tools/failure_classifier.py`](../backend/app/tools/failure_classifier.py) | Pure parser of pytest / Node output: `passed`, `assertion`, `crash`, `harness_error`, `timeout`. |
| Frontend hook | [`frontend/src/lib/useAgentStream.ts`](../frontend/src/lib/useAgentStream.ts) | Reducer that folds `AgentEvent`s into UI state (stages, findings, patches). |

## 3. State machine & node contracts

### 3.1 Graph topology

```mermaid
stateDiagram-v2
    [*] --> context_agent
    context_agent --> breaker_agent: PR ingested
    context_agent --> [*]: GitHub error (not found, private, rate limited)
    breaker_agent --> verifier_agent
    verifier_agent --> patch_agent: verified_bugs not empty
    verifier_agent --> [*]: no verified bugs (patch skipped)
    patch_agent --> human_approval
    human_approval --> [*]: approve or reject

    note right of human_approval
        interrupt() pauses the run.
        State is checkpointed by thread_id = run_id.
        Resumed by POST /runs/{id}/approve.
    end note
```

Routing is implemented in [`workflow.py`](../backend/app/graph/workflow.py):

- `route_after_context`: if `state.error` is set (the PR could not be ingested), the graph ends. The
  context agent has already streamed an `error` event, so the runner emits no completion summary.
- `route_after_verification`: if `state.verified_bugs` is empty the graph ends and the runner emits a
  `node_skipped` event for `patch_agent`.

The checkpointer's serializer is constructed with an explicit allow-list of Kestrel's Pydantic models and
enums (`checkpoint_allowed_types`), so pause/resume keeps working under LangGraph's strict msgpack mode,
which future LangGraph releases make the default.

**Target topology additions** (Phases 2–3):

- **Breaker refinement cycle:** `verifier_agent → breaker_agent` when tests fail for *harness* reasons
  (collection/import errors in the generated test), bounded by a max-iteration counter in state.
- **Patch re-verification cycle:** `patch_agent → verifier_agent` to confirm each proposed patch makes its
  reproduction test pass *and* does not break the existing suite, before it is shown to a human.

### 3.2 Shared state

`KestrelGraphState` (Pydantic model). Nodes return **partial updates**: dicts containing only the fields they
own. LangGraph merges them into the checkpointed state.

| Field | Type | Written by | Read by |
| --- | --- | --- | --- |
| `run_id` | `str` | API | all (event attribution, checkpoint thread) |
| `pr` | `PRInput` | API | context, patch, human_approval |
| `diff_context` | `DiffContext \| None` | context | breaker, verifier |
| `test_cases` | `list[AdversarialTestCase]` | breaker | verifier |
| `proofs` | `list[VerificationProof]` | verifier | runner (summary) |
| `verified_bugs` | `list[BugFinding]` | verifier | router, patch |
| `patches` | `list[PatchProposal]` | patch, human_approval | human_approval |
| `approved` | `bool \| None` | human_approval | runner (summary) |
| `error` | `str \| None` | context | router, runner (suppresses completion summary) |

### 3.3 Node contracts

#### ContextAgent: [`agents/context_agent.py`](../backend/app/agents/context_agent.py)

| | |
| --- | --- |
| **Input** | `pr: PRInput`. Any GitHub PR URL form (`http(s)`, `www.`, `/files`, `/commits/<sha>`, query, fragment) is accepted and normalized to `https://github.com/<owner>/<repo>/pull/<n>`. |
| **Output** | `diff_context: DiffContext`: metadata (title, body, state, author, base/head refs and SHAs), dominant `language`, `files: list[ChangedFile]`, `modified_symbols: list[ModifiedSymbol]`, `related_files: list[RelatedFile]`. On GitHub failure: `error: str` instead. |
| **Implemented** | Pipeline below. Emits a progress event per stage (metadata, files, symbols, related files, cache hits). |
| **Target** | Live MCP server transport behind the same tool interface; tree-sitter for JS/TS; referenced-type resolution; pgvector embeddings for semantic (near-duplicate) cache hits. |

**Ingestion pipeline (implemented):**

```mermaid
flowchart LR
    A["get_pull_request<br/>(metadata, head_sha)"] --> B{"Diff cache<br/>(repo, PR, head_sha)"}
    B -- hit --> Z["DiffContext"]
    B -- miss --> C["get_pull_request_files<br/>(paginated)"]
    C --> D["get_file_contents @ head_sha<br/>(code first, ≤ 25 files)"]
    D --> E["parse hunks →<br/>changed lines"]
    E --> F["resolve modified symbols<br/>(Python ast / JS-TS scan)"]
    F --> G["get_repository_tree →<br/>rank related files"]
    G --> H["fetch ≤ 5 related files<br/>(char budget)"]
    H --> I["cache store"] --> Z
```

| Stage | Behavior |
| --- | --- |
| **Tools** ([`github_mcp.py`](../backend/app/tools/github_mcp.py)) | Named after the official GitHub MCP server tools (`get_pull_request`, `get_pull_request_files`, `get_file_contents`, `get_repository_tree`), returning typed models from [`schemas/github.py`](../backend/app/schemas/github.py). Executed directly against GitHub REST v3 with `httpx.AsyncClient`, so no MCP server is required. |
| **Auth** | `GITHUB_TOKEN` is sent as a Bearer token when set (5,000 req/h). Without it, public repos work under the unauthenticated limit (60 req/h). A typical PR costs roughly 10–20 requests. |
| **Errors** | `GitHubNotFoundError` (404, with a private-repo hint), `GitHubAuthError` (401 bad token, 403 forbidden), `GitHubRateLimitError` (429, or 403 with `x-ratelimit-remaining: 0` / secondary-limit message), `GitHubUnavailableError` (network). 5xx and network errors retry with exponential backoff; a `Retry-After` of ≤ 5 s is waited out inline. |
| **Contents** | Fetched at `head_sha` (and optionally `base_sha`) for up to `GITHUB_MAX_CONTENT_FILES` non-removed files, code files and larger changes first. Base64 is decoded defensively. Known binary extensions are skipped without a request; files over 250 KB, containing NUL bytes, or not valid UTF-8 are skipped with a recorded `content_skipped_reason`. |
| **Changed lines** | Unified-diff hunks (`@@ -a,b +c,d @@`) are parsed to HEAD-side line numbers: added lines, plus one anchor line per run of deletions (the line above, so a deletion at the end of a body is attributed to that body). |
| **Modified symbols** | Each changed line maps to the **innermost** enclosing function, method, or class. Python uses the stdlib `ast` (decorator-inclusive spans, nested and conditional definitions). JS/TS masks strings, template literals, and comments, then matches declarations (`function`, `class`, arrow/function-expression constants, class methods) and their brace-balanced bodies. |
| **Related files** | From the recursive tree at `head_sha`: **tests** of changed modules (`test_x.py`, `x_test.py`, `x.test.ts`, `x.spec.tsx`, including `_x.py` → `test_x.py`), **imported modules** (resolved Python absolute/relative imports and JS/TS relative and `@/` imports), and **callers** (same-language neighbors that are only kept if their content references a modified symbol or imports the module). Vendored/build dirs, non-code, and oversized files are excluded. At most `CONTEXT_MAX_RELATED_FILES` (5) are kept, within `CONTEXT_RELATED_CHAR_BUDGET` characters. |
| **Cache** | See [§8](#8-persistence). Metadata is always fetched first (one request) to learn `head_sha`; on a hit, nothing else is fetched. |

#### BreakerAgent: [`agents/breaker_agent.py`](../backend/app/agents/breaker_agent.py)

| | |
| --- | --- |
| **Input** | `diff_context: DiffContext` |
| **Output** | `test_cases: list[AdversarialTestCase]` (1–`BREAKER_MAX_TESTS`, default 5). Each has `title`, `target_file`, `target_symbol`, `category` (`edge_case`, `null_state`, `type_mismatch`, `logic_flaw`, `concurrency`), `severity`, a falsifiable `hypothesis`, `test_filename`, self-contained `test_code`, `setup_commands`, and `run_command`. On failure: `error: str`. |
| **Implemented** | One **Gemini** call (`GEMINI_MODEL`, default `gemini-3.6-flash`) with JSON-schema structured output bound to `BreakerPlan`; the reply is validated by Pydantic, and if the provider-side parse fails, the raw text is validated strictly as JSON (anything else is rejected). The prompt contains the PR metadata, modified symbols, unified diffs, full HEAD contents of changed files, and related files, in that priority order within `BREAKER_PROMPT_CHAR_BUDGET`, wrapped in `<pull_request>` tags declared as untrusted data. Docs-only PRs skip the LLM entirely. Telemetry: prompt size, a heartbeat every 4 s while the model reasons, the model's analysis, token usage, and one event per hypothesis. Missing key → clear `error` event and the run ends. |
| **Normalization** | LLM output is untrusted: tests targeting files outside the PR's changed code are dropped; `test_filename` must be a safe repo-root name with the right extension (else replaced); `run_command` is **replaced** by Kestrel's canonical command so output stays parseable (`python -m pytest -q --tb=native --noconftest …`, `node <file>`, or `tsx <file>`); `setup_commands` pass an allow-list (`pip install` / `npm install` of package names only). |
| **Target** | Static pre-check that the test parses and calls `target_symbol`; oracle labeling (crash / contract / invariant / behavioral) per test; a bounded `verifier → breaker` refinement cycle for harness errors. |

#### SandboxVerifierNode: [`agents/verifier_agent.py`](../backend/app/agents/verifier_agent.py)

| | |
| --- | --- |
| **Input** | `test_cases`, `diff_context` |
| **Output** | `proofs: list[VerificationProof]` (`passed`, `exit_code`, `stdout`, `stderr`, `duration_ms`, `sandbox_provider`, `command`, `failure_kind`, `exception_type`, `failure_signature`, `deterministic`, `reruns`, `base_result`) and `verified_bugs: list[BugFinding]`. On failure: `error: str`. |
| **Rule** | **A test that passes is discarded.** Only `assertion` and `crash` verdicts can become `BugFinding`s; the schema rejects anything else. |
| **Implemented** | One E2B microVM per run (§5.2). Runtime tooling (pytest, tsx) and allow-listed setup commands are installed once; tests then run **sequentially** through the filter in §4.2, emitting `finding_discarded` (with `reason`) or `finding_verified` (with the full proof). Missing `E2B_API_KEY` → clear `error` event; results are never simulated. |
| **Target** | Semantic diff filter (failing frames must touch changed hunks), Docker fallback runner, and parallel execution. |

#### PatchAgent + HITL gate: [`agents/patch_agent.py`](../backend/app/agents/patch_agent.py)

| | |
| --- | --- |
| **Input** | `verified_bugs` |
| **Output** | `patches: list[PatchProposal]` (`finding_id`, `summary`, unified `diff`, `status`). After approval: statuses become `posted` / `rejected`, `approved` is set. |
| **Implemented** | `patch_agent` emits template patches and an `awaiting_approval` event. A separate `human_approval` node calls `langgraph.types.interrupt()`; the run resumes via `Command(resume=ApprovalDecision)`, posts the selected patches through `GitHubClient.post_patch_comment` (stub), and marks the rest `rejected`. |
| **Target** | LLM-generated minimal diff, constrained to the hunks implicated by the failing stack frames; re-verified in the sandbox (repro test now passes, existing tests still pass) before proposal; posted as a GitHub review with `suggestion` blocks plus the reproduction test and trace. |

> **Why approval is a separate node:** LangGraph re-executes an interrupted node from the start on resume.
> Isolating `interrupt()` in its own node means patch generation (expensive, non-deterministic) never re-runs
> when a human clicks *Approve*.

### 3.4 Schema-level invariants

Invariants enforced by the type system rather than by convention:

- `PRInput.pr_url` must match the GitHub PR URL pattern (HTTP 422 otherwise) and is normalized to its
  canonical form. The frontend validator mirrors the same pattern.
- String fields are never whitespace-stripped by the base model: file contents and patches are preserved
  byte-for-byte so analyzer line numbers stay exact.
- `BugFinding.proof.passed` **must be `False`**. Constructing a finding from a passing test raises a
  validation error ([`pr_schema.py`](../backend/app/schemas/pr_schema.py), covered by
  `test_bug_finding_rejects_passing_proof`).
- All models use `extra="forbid"`: LLM structured outputs with hallucinated fields are rejected, not silently
  dropped.
- `VerificationProof.duration_ms >= 0`; `sandbox_provider ∈ {e2b, docker, simulated}` so simulated proofs can
  never masquerade as real ones in audit logs.

## 4. The zero-false-positive guarantee

### 4.1 What is actually guaranteed

Precision about the claim matters:

> **Kestrel never reports a finding unless a concrete test, targeting code changed in the PR, fails
> reproducibly in an isolated sandbox against the PR's head commit, for a reason located in that code.**

This eliminates the dominant failure mode of LLM reviewers: hallucinated issues with no executable evidence.
It does **not** by itself prove the test's *expectation* is what the author intended (the test-oracle
problem). Kestrel addresses that with oracle grading ([§4.3](#43-the-oracle-problem)) and measures it
directly with precision in evaluation ([§7](#7-evaluation-methodology)).

### 4.2 The filter pipeline

Each candidate passes through progressively stricter gates. Failing any gate discards it with a recorded
`reason` (streamed as a `finding_discarded` event). Dashed gates are not implemented yet.

```mermaid
flowchart TD
    T["Generated test case<br/>(normalized)"] -.-> G0{"Static check (target):<br/>parses, calls target symbol"}
    T --> G1{"Run on HEAD<br/>(E2B microVM)"}
    G0 -.-> G1
    G1 -- "exit 0" --> X1["Discard: hypothesis disproven"]
    G1 -- "timeout" --> X6["Discard: timed out (inconclusive)"]
    G1 -- "non-zero" --> G2{"Classify failure:<br/>exit code + traceback / stack"}
    G2 -- "syntax / import / collection error,<br/>or exception raised in the test itself" --> X2["Discard: broken test"]
    G2 -- "assertion failed, or exception<br/>raised in product code" --> G5{"Determinism:<br/>re-run, same signature?"}
    G5 -- "no" --> X5["Discard: flaky"]
    G5 -- "yes" --> G4{"Same test on BASE<br/>(target file existed)"}
    G4 -- "fails identically" --> X4["Discard: pre-existing<br/>(not introduced by this PR)"]
    G4 -- "passes / differs / N/A" --> G3{"Semantic diff filter (target):<br/>frames touch changed hunks"}
    G3 --> V["Verified BugFinding<br/>+ VerificationProof"]
    classDef target stroke-dasharray: 5 4
    class G0,G3 target
```

| Gate | Status | Mechanism | False positive it removes |
| --- | --- | --- | --- |
| **Static check** | Target | AST parse; verify the test calls `target_symbol`. | Tests that don't exercise the change. |
| **Exit code** | **Implemented** | Canonical runner command per language. Exit 0 → discard. | The LLM's hypothesis was simply wrong. |
| **Failure classification** | **Implemented** | [`failure_classifier.py`](../backend/app/tools/failure_classifier.py) parses pytest native tracebacks and Node error stacks. `ImportError`/`SyntaxError`/module-not-found, pytest exit codes 2–5, fixture errors, and any exception whose innermost repository frame is the **test file** are harness errors. `AssertionError` / `pytest.fail` / `DID NOT RAISE` → `assertion`; an exception whose innermost repository frame is **product code** → `crash`. | Broken generated tests that "fail" for reasons unrelated to the PR. |
| **Determinism check** | **Implemented** | Re-run `VERIFIER_DETERMINISM_RERUNS` times (default 1) with `PYTHONHASHSEED=0`, `TZ=UTC`; require the identical signature `(exception type, innermost product/test frame)`. | Flaky, timing- or order-dependent failures. |
| **Differential base run** | **Implemented** | A `repo_base` workspace (HEAD copy with the PR's files reverted to `base_sha`; added files removed) runs the same test. Compared on `(verdict, exception type, test line)` so moved product lines don't matter. `failed_same` → discard; `passed`, `failed_different`, `not_applicable` (new code), `error` are recorded on the proof. | Blaming the PR for pre-existing bugs. |
| **Semantic diff filter** | Target | Intersect failing frames with changed hunks plus the impact set. | Failures in untouched code, third-party bugs. |

### 4.3 The oracle problem

A failing assertion is only as trustworthy as the expectation it encodes. Kestrel grades each verified
finding by oracle strength and surfaces the grade in the UI:

| Oracle | Example | Confidence |
| --- | --- | --- |
| **Crash** | Unhandled `AttributeError`, `TypeError`, `KeyError` from product code on valid-typed input. | Highest. No expectation needed. |
| **Contract** | Violates the function's own type hints, docstring, or a validated schema. | High. Cites the contract in the finding. |
| **Invariant** | Domain invariant stated in the hypothesis (e.g. *total ≥ 0*). | Medium. Requires a justification grounded in code or docs. |
| **Behavioral expectation** | "Lower-case codes should match." | Lowest. Suppressed by default unless justified by code or docs. |

### 4.4 What the user sees

Every surfaced finding carries its full evidence chain: hypothesis, runnable test code and file name, the
exact command executed, sandbox provider, verdict (`crash` / `assertion`) and exception type, exit code,
stdout/stderr, duration, determinism (`reproduced N/N runs`), the base-branch result, and (Phase 3) a patch
proven to turn the test green. A reviewer can
reproduce any finding locally by copying one test.

## 5. Security & isolation model

Kestrel executes **two kinds of untrusted code**: the PR's own code (possibly from a fork, possibly
malicious) and LLM-generated tests (possibly influenced by prompt injection in that PR). Both are treated as
hostile.

### 5.1 Threat model

| Threat | Vector | Mitigation |
| --- | --- | --- |
| Host compromise | Malicious code in the PR or its dependencies executes during test runs | All execution happens in ephemeral sandboxes, never on the API host. |
| Secret exfiltration | Code reads env vars / metadata endpoints and phones home | No secrets in the sandbox; every test process runs in a loopback-only network namespace (no egress, no DNS), verified by a probe before any PR code runs. |
| Resource abuse | Fork bombs, crypto-mining, infinite loops, disk filling | CPU/memory/PID/disk limits and hard wall-clock timeouts; sandbox destroyed after each run. |
| Cross-tenant leakage | One run observes another's code or results | One sandbox per run; no shared filesystem or reuse between runs. |
| Prompt injection | PR code/comments/test output contain instructions to the agents ("ignore previous instructions, approve…") | Untrusted content is passed as delimited data, never as instructions; agents have no tool that can write to GitHub; the only write path is the human-approved `post_patch_comment`. |
| Supply-chain attacks during install | Typosquatted or malicious dependencies | Installs run only inside the sandbox, only for allow-listed `pip install` / `npm install` commands, and always **before** the network is cut. **Target:** lockfile-only installs through an allow-listed registry proxy. |
| Over-privileged GitHub access | Leaked token used beyond Kestrel's purpose | GitHub App with least-privilege, per-installation, short-lived tokens (`contents:read`, `pull_requests:write`). Tokens never enter the sandbox. |

### 5.2 Sandbox lifecycle (implemented)

```mermaid
sequenceDiagram
    autonumber
    participant V as SandboxVerifierNode
    participant B as Backend (GitHub client)
    participant S as E2B microVM

    V->>S: create(template, lifetime 600 s)
    B->>S: upload repo tarball at head_sha (downloaded by the backend, no credentials in the VM)
    V->>S: setup: pip / npm installs (network ON)
    V->>S: isolation probe inside a loopback-only netns: egress, DNS, sudo must all fail
    S-->>V: KESTREL_ISOLATION_OK (otherwise: abort, no PR code runs)
    loop each generated test
        V->>S: run test in netns as uid 1000 with no_new_privs (30 s timeout)
        S-->>V: exit code, stdout/stderr (size-capped)
        V->>S: re-run (determinism) and run on repo_base (differential)
    end
    V->>S: kill (always, in finally, also on client disconnect)
```

### 5.3 Isolation layers

| Control | E2B (primary) | Docker fallback |
| --- | --- | --- |
| Isolation boundary | Firecracker microVM (separate kernel) | Container (shared kernel). Use the gVisor `runsc` runtime in production. |
| Filesystem | Ephemeral VM disk | `--read-only` root FS + size-limited `tmpfs` for `/tmp` and the work dir |
| Network | Setup runs with network; every test runs in a fresh **loopback-only network namespace** (`unshare --net`), verified by a probe; fail closed | `--network none` for the test phase |
| Privileges | Tests run as the unprivileged sandbox user via `setpriv` with all capabilities dropped and `no_new_privs` set, so `sudo` / `nsenter` cannot be used to leave the namespace | `--user 10001`, `--cap-drop ALL`, `--security-opt no-new-privileges`, default seccomp profile |
| Resources | Template CPU/RAM limits + sandbox timeout | `--cpus`, `--memory`, `--pids-limit`, `--ulimit` |
| Lifetime | `kill()` in `finally`; hard VM lifetime `SANDBOX_LIFETIME_SECONDS` (600 s); per-test `SANDBOX_TEST_TIMEOUT_SECONDS` (30 s); per-setup-command 180 s | `--rm`; container killed on timeout |
| Output | Captured and truncated before entering state or prompts | Same |

**Implemented (E2B):** one ephemeral microVM per verification run, created with a hard lifetime and killed in
a `finally` block, including on errors. The backend downloads the repository tarball at `head_sha` (≤
`SANDBOX_MAX_SNAPSHOT_BYTES`, 40 MB) with its own credentials and uploads the bytes, so **no token ever enters
the VM**; if the snapshot is unavailable it falls back to the changed + related files. Test files are written
only into the workspace; paths from GitHub are normalized and traversal is rejected. Output is capped
(`SANDBOX_MAX_OUTPUT_CHARS`) before it enters state, events, or prompts.

**Network isolation (implemented):** dependency setup runs with network access; then, before any PR code
executes, an isolation probe runs **inside** the same wrapper used for tests and must confirm that outbound
TCP, DNS resolution, and `sudo` all fail. Only then do tests run, each in a new loopback-only network
namespace (`sudo unshare --net` → `ip link set lo up` → `setpriv --reuid/--regid --no-new-privs
--inh-caps=-all --bounding-set=-all`). If the probe cannot confirm isolation the verifier aborts with an
`error` event and no PR code is executed (fail closed); `execute()` also enforces this itself as defense in
depth. Network failures raised by product code under isolation (`gaierror`, `ConnectionError`, `URLError`,
`ENOTFOUND`, `fetch failed`, …) are classified as environmental harness errors, never as bugs.
`SANDBOX_NETWORK_ISOLATION=false` disables this for local debugging only and is announced in the stream.

*Why not E2B's network API?* E2B exposes runtime egress rules (`update_network`), but in live testing on this
account neither `deny_out: ["0.0.0.0/0"]` nor `allow_internet_access: false` blocked new outbound connections
from inside a running sandbox, and disabling internet at creation also cut the command channel. Isolation is
therefore enforced inside the VM and proven per run rather than assumed.

Verified live (E2B, Dec 2026): egress and DNS blocked, loopback works, uid 1000, `PYTHONPATH` preserved,
`sudo` / `sudo nsenter -t 1 -n` blocked, interface creation denied; an exfiltration test (`urlopen`) was
classified as environmental and a normal test still passed.

**Remaining gaps (tracked in the roadmap):** no lockfile-only install through a registry allow-list proxy,
and no Docker fallback runner.

### 5.4 Secret handling

- Secrets are loaded only via Pydantic `BaseSettings` ([`core/config.py`](../backend/app/core/config.py)) and
  stored as `SecretStr`, which redacts them in `repr`, logs, and tracebacks.
- No secret is ever passed into a sandbox, a prompt, or an `AgentEvent`.
- `.env` files are git-ignored; only `.env.example` placeholders are committed.

## 6. Streaming & observability

### 6.1 Event model

Every user-visible state change is an `AgentEvent`:

```json
{
  "run_id": "7d3955ae6a4143fcbda8d5e5ff5292f5",
  "agent": "verifier_agent",
  "type": "finding_verified",
  "message": "Verified bug: apply_discount: null state",
  "data": { "finding": { "...": "BugFinding" } },
  "timestamp": "2026-12-05T20:31:02.118Z"
}
```

| `type` | Emitted when | UI effect |
| --- | --- | --- |
| `node_started` / `node_progress` / `node_completed` | Node lifecycle and intermediate reasoning | Stage status + live log line |
| `node_skipped` | Router bypassed a node (no verified bugs) | Stage shown as skipped |
| `finding_verified` / `finding_discarded` | Verifier gate outcome | Proof card appears / discard counter increments |
| `patch_proposed` | Patch drafted | Diff attached to its proof card |
| `awaiting_approval` | Graph interrupted for HITL | Approve / Reject controls enabled |
| `pipeline_completed` | Run finished (or resumed run finished) | Final summary |
| `error` | A node stopped the run (e.g. `context_agent` on a GitHub failure, with `data.error_type`), or an unhandled exception | Running stage marked failed, error banner |

### 6.2 Transport

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser (useAgentStream)
    participant A as FastAPI (routes.py)
    participant R as runner.py
    participant G as LangGraph
    participant N as Node

    B->>A: POST /api/v1/analyze {pr_url}
    A-->>B: 200 text/event-stream, X-Run-Id
    A->>R: start_run(run_id, pr)
    R->>G: astream(state, stream_mode=["custom","updates"])
    loop each node
        G->>N: invoke(state)
        N->>G: get_stream_writer()(AgentEvent)
        G-->>R: ("custom", AgentEvent)
        R-->>B: data: {AgentEvent JSON}
    end
    G-->>R: ("updates", {"__interrupt__": ...})
    R-->>B: stream ends after awaiting_approval
    B->>A: POST /api/v1/runs/{run_id}/approve {approved, patch_ids}
    A->>R: resume_run → Command(resume=decision)
    R-->>B: remaining events + pipeline_completed
```

Implementation notes:

- Nodes emit events through LangGraph's **custom stream channel** (`get_stream_writer`), so agents
  stay decoupled from HTTP. The same events can feed tests, logs, or a queue.
- The browser uses `fetch` + `ReadableStream` rather than `EventSource`, because analysis is a `POST` with a
  JSON body. The parser handles both `\n` and `\r\n` framing and ignores keep-alive comments.
- `X-Run-Id` is exposed via CORS so clients can correlate runs before the first event arrives.
- Closing the tab aborts the fetch; a paused run survives in the checkpointer and can still be approved.

### 6.3 Tracing

| Langfuse object | Maps to | Captured |
| --- | --- | --- |
| **Trace** | One `run_id` | PR URL, repo, `head_sha`, final verdict counts, total cost |
| **Span** | One node execution | Latency, input/output state sizes, gate outcomes |
| **Generation** | One LLM call | Model, prompt/completion tokens, cost, structured-output validation result |
| **Score** | Human decision & eval labels | `approved` / `rejected` per patch, precision labels from golden-set runs |

Human approve/reject decisions are recorded as **scores** on the trace, giving a continuous,
production-derived precision signal in addition to offline evals.

**Implemented:** when `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` are set, every Gemini call made by the
breaker carries a Langfuse LangChain callback (`get_langchain_callbacks()` in
[`core/observability.py`](../backend/app/core/observability.py)), tracing prompt, completion, tokens, cost,
and latency; without keys tracing is a no-op. Token counts are also streamed to the UI. **Target:** run-level
traces with one span per node, and human decisions recorded as scores.

## 7. Evaluation methodology

Kestrel's core claim is quantitative, so it is measured continuously against a **golden dataset**.

### 7.1 Dataset construction

- **Positives:** public GitHub PRs that were later **reverted** or followed by a **fix commit** referencing
  them, where the bug is reproducible by a test. The fix commit provides ground truth for the bug's location.
- **Negatives:** merged PRs with no subsequent fix or revert after a fixed window, including refactors, to
  measure noise on clean code.
- **Target size:** 50+ PRs across Python and TypeScript, pinned by commit SHA so runs are reproducible.
- Stored under `backend/tests/golden/` as typed fixtures (PR URL, `head_sha`, expected bug locations).

### 7.2 Metrics

| Metric | Definition | Target |
| --- | --- | --- |
| **Precision** (primary) | Verified findings that match a real bug ÷ all verified findings | ≥ 0.95 |
| **Recall** | Known bugs found ÷ known bugs in dataset | Tracked; maximized subject to precision |
| **False findings per clean PR** | Mean findings on negative PRs | ≈ 0 |
| **Patch validity** | Patches that make the repro pass *and* keep the existing suite green | ≥ 0.9 |
| **Cost / latency per PR** | Langfuse totals, p50 / p95 | Budgeted per phase |

### 7.3 Harness

- **Pytest** runs the pipeline against each golden PR and asserts structural invariants (schemas valid,
  every finding has a failing proof, no `simulated` proofs in real mode).
- **DeepEval** scores the LLM-judged parts: hypothesis faithfulness to the diff, patch minimality, and
  finding-description correctness against ground truth.
- Results are pushed to Langfuse as dataset runs, so prompt or model changes are compared run-over-run.
  A precision regression fails CI.

### 7.4 Regression benchmark baseline (Phase 2.5)

**Implemented** in [`benchmarks/`](../benchmarks/README.md). This is the seed for the golden dataset above:

- **Datasets:** the schema lives in `benchmarks/schema.py`, and there are two frozen manifests.
  - `benchmarks/manifest.json` (`kestrel-local-v1`, the default) holds 20 offline PRs served from local git
    fixtures: 12 regressions across `null_boundary`, `off_by_one`, `type_coercion`, `exception_handling`, and
    `state_invariant`, plus 8 clean refactors. `scripts/build_benchmark_fixtures.py` builds them with pinned
    authors, dates, and an isolated git config, so the SHAs are identical on every machine. A hidden oracle (kept
    out of the fixture, so the LLM never sees it) checks each label: it passes on BASE and fails on HEAD for
    regressions, and passes on both for clean PRs.
  - `benchmarks/manifest_github.json` (`kestrel-regression-v1`) holds 20 real Python PRs: 12 that introduced a
    regression confirmed by an upstream fix, and 8 clean PRs (mostly those fixes). Each one is pinned by the
    `base_sha` / `head_sha` from the GitHub API and carries evidence links.
- **Local ingestion:** for a case with `local_fixture_dir`, the adapter points `github_mcp.get_github_client` at
  `benchmarks/local_github.py::LocalGitClient` for that run. This is a GitHub-shaped, read-only client that
  serves PR metadata, patches, file contents, the tree, and a `git archive` tarball from the fixture. The agents'
  ingestion, the breaker LLM, and the sandbox verifier are unchanged. Only the data source differs, and no
  request goes to GitHub.
- **Harness:** `scripts/run_benchmark.py` runs the compiled graph from `build_graph()` on a private
  checkpointer. It stops at the HITL interrupt or at `END` and never approves or posts anything. Its only hook
  is a pass-through wrapper on the breaker LLM that records the plan size and token usage. Detection logic is
  untouched.
- **Scoring:** REGRESSION means at least one verified finding. CLEAN needs a decisive execution behind it.
  Anything else, including SHA drift, is INCONCLUSIVE. The report covers precision, recall, F1, FPR,
  inconclusive rate, symbol localization, median latency, and estimated cost. Results go to
  `benchmarks/results/<tag>.json` and `<tag>.md`, stamped with the manifest SHA-256 and the Kestrel commit.
- **Provider errors:** only transient provider errors (503/429) are retried, and verdicts never are. A run that
  is still rate-limited after its retries saves its progress and stops. `--resume` continues it against the same
  manifest, so free-tier quotas can't produce a run full of INCONCLUSIVE rows.
- **Target:** grow the set to 50+ cases (Phase 4), mirror runs into Langfuse datasets, and gate CI on precision.

## 8. Persistence

| Data | Store | Status |
| --- | --- | --- |
| Graph checkpoints (pause/resume, crash recovery) | LangGraph checkpointer | **Implemented:** `InMemorySaver`, with a strict msgpack allow-list. Checkpoints are deleted when a run completes, fails, or its client disconnects; runs paused for approval expire after `HITL_PENDING_TTL_SECONDS` (24 h). **Target:** `AsyncPostgresSaver` on Supabase, so paused runs survive restarts and horizontal scaling. |
| Diff cache | `pr_diff_cache`, keyed by `(repo_full_name, pr_number, head_sha)` | **Implemented:** two tiers in [`core/cache.py`](../backend/app/core/cache.py): L1 in-process TTL + LRU (always on), L2 Supabase when configured. |
| Semantic diff cache | `pr_diff_cache.embedding vector(1536)` + HNSW index | **Schema implemented;** embedding generation and similarity lookup are Target. |
| Run audit log (events, proofs, decisions) | `audit_runs` keyed by `run_id` | **Schema implemented;** writes are Target (Phase 3). |
| Golden dataset & eval results | Repo fixtures + Langfuse datasets | **Implemented (seed):** frozen 20-PR GitHub manifest, 20-PR offline local-fixture manifest, and JSON/Markdown results in `benchmarks/` ([§7.4](#74-regression-benchmark-baseline-phase-25)). **Target (Phase 4):** 50+ PRs, Langfuse dataset runs. |

**Schema:** [`backend/migrations/001_init_kestrel.sql`](../backend/migrations/001_init_kestrel.sql)
(idempotent) enables `pgvector` and creates `pr_diff_cache` and `audit_runs` with format checks on SHAs,
`updated_at` triggers, and **row-level security enabled with no policies**: Supabase exposes public tables
over PostgREST, so only the backend's service role can read or write them.

**Cache semantics:** the key includes the head commit SHA, so a cached `DiffContext` can never be stale:
a new push produces a new key. The TTL (`DIFF_CACHE_TTL_SECONDS`) only bounds storage. L2 hits warm L1.
Any Supabase error is logged and the call degrades to L1; the cache never fails a run. L1 stores JSON, so
callers never share mutable objects.

Local development uses the `pgvector/pgvector:pg16` container from
[`docker-compose.yml`](../docker-compose.yml), which applies the migrations on first start. It has no
PostgREST layer, so the backend's L2 cache is active only against Supabase; locally the L1 cache is used.

## 9. Failure modes & error handling

| Failure | Behavior |
| --- | --- |
| Invalid PR URL | `422` before any work starts. |
| PR not found / private repo without access | `context_agent` streams an `error` event (`GitHubNotFoundError` / `GitHubAuthError`) with a hint about `GITHUB_TOKEN`; the run ends cleanly and the server keeps serving. |
| GitHub rate limit | Short `Retry-After` (≤ 5 s) waited out once; otherwise an `error` event with the reset time and, if unauthenticated, a hint to set `GITHUB_TOKEN`. |
| GitHub 5xx / network failure | Retried with exponential backoff (`GITHUB_MAX_RETRIES`), then an `error` event. |
| Binary, oversized, or undecodable file | Skipped with `content_skipped_reason`; analysis continues on the remaining files. |
| Supabase cache unavailable | Logged; falls back to the in-memory tier. |
| Unhandled exception in a node | Runner catches it, emits an `error` event, closes the stream; the UI marks the running stage failed. |
| Approval for an unknown or already-resolved run | `404` (checked via the checkpointer's `next` nodes). |
| Duplicate approval while the first is still streaming | `409 Conflict`. |
| More than `MAX_CONCURRENT_RUNS` (default 4) pipelines at once | `429 Too Many Requests`; each run may hold a Gemini call and an E2B microVM. |
| Client disconnects mid-run | The SSE layer closes the pipeline generator (`aclosing`), which kills the microVM, releases the run slot, and deletes the checkpoint immediately. **Target:** runs decoupled from the HTTP connection with SSE reconnection via `Last-Event-ID`. |
| Stream ends without a terminal event | The frontend marks the run as a connection error instead of spinning forever, and reverts optimistic approve/reject states. |
| Sandbox network isolation cannot be verified | `error` event (`SandboxError`); no PR code is executed. |
| Pathologically nested source (e.g. 60k-term expression) | `ast` `RecursionError` is caught; the file contributes no symbols instead of failing the run. |
| Gemini or E2B not configured | `breaker_agent` / `verifier_agent` streams an `error` event naming the missing variable; the run ends. Results are never simulated. |
| Gemini request fails (quota, timeout, retired model) | Two transport retries, then an `error` event with the provider's message. |
| LLM output does not match the schema | Rejected with an `error` event (no partial tests). **Target:** one retry with the validation error fed back. |
| Sandbox cannot start (auth, quota) | `error` event (`SandboxError`); the run ends. |
| Unexpected failure mid-verification | The microVM is still killed (`finally`); the runner streams an `error` event. |
| Sandbox timeout | Proof recorded with `failure_kind: timeout`; discarded as inconclusive, never a verified bug. |
