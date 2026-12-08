# Kestrel regression benchmark

Frozen, reproducible datasets of pull requests and a harness that runs Kestrel's **unmodified** pipeline
(ingestion → Gemini breaker → E2B sandbox verifier) on each one and scores the result.

| File | Purpose |
| --- | --- |
| [`manifest.json`](./manifest.json) | **Default.** `kestrel-local-v1`: 20 offline PRs from local git fixtures (12 regressions, 8 clean refactors) |
| [`manifest_github.json`](./manifest_github.json) | `kestrel-regression-v1`: 20 real GitHub PRs (12 regressions, 8 clean) with upstream evidence |
| [`schema.py`](./schema.py) | Pydantic v2 schema for cases, per-case results, metrics, and the report artifact |
| [`harness.py`](./harness.py) | Verdict rules, classification, metrics, runner, Markdown rendering |
| [`kestrel_pipeline.py`](./kestrel_pipeline.py) | Adapter that runs the real LangGraph pipeline and only observes it |
| [`local_repo.py`](./local_repo.py) / [`local_github.py`](./local_github.py) | Isolated git helpers and the GitHub-shaped `LocalGitClient` that serves a fixture PR |
| [`../scripts/build_benchmark_fixtures.py`](../scripts/build_benchmark_fixtures.py) | Builds the 20 fixture repositories, verifies every label, and freezes/verifies the SHAs |
| [`../scripts/run_benchmark.py`](../scripts/run_benchmark.py) | CLI |
| `fixtures/` | Build output (git-ignored): one git repository per local case |
| `results/<tag>.json` / `results/<tag>.md` | Machine-readable artifact and human-readable summary per run |

## Running

From the repository root (the backend's `uv` environment supplies the dependencies):

```bash
# 1. Build the local fixtures (about 3 s), check all 20 labels (about 10 s), and confirm the SHAs match the manifest.
uv run --project backend python scripts/build_benchmark_fixtures.py

# 2. Check the wiring offline: fixtures exist, the SHAs match, and Kestrel's own ingestion resolves each
#    target_symbol as a modified symbol. No LLM, sandbox, or network calls.
uv run --project backend python scripts/run_benchmark.py --dry-run

# 3. Live: one case first, then the whole suite
uv run --project backend python scripts/run_benchmark.py --case-id PR-001 --tag trace_local_pr001
uv run --project backend python scripts/run_benchmark.py --tag baseline_local

# The real-GitHub dataset
uv run --project backend python scripts/run_benchmark.py --manifest benchmarks/manifest_github.json --tag baseline_main
```

Options: `--manifest`, `--output-dir` (default `benchmarks/results`), `--tag` (default `baseline_local`),
`--case-id` (repeatable), `--limit N`, `--dry-run`, `--resume`, `--retries N` (default 3),
`--retry-backoff S` (default 30, doubling), `--case-timeout` (seconds, default 900), and
`--price-input-per-mtok` / `--price-output-per-mtok` / `--price-sandbox-per-second` for the cost estimate.

Live runs read `GEMINI_API_KEY` and `E2B_API_KEY` from `backend/.env`, the same way the server does.
`GITHUB_TOKEN` is only needed for the GitHub manifest. If the LLM or sandbox key is missing, or a local fixture is
missing or has drifted, the CLI exits with code 2 before running anything. Cases run one at a time, and the
artifact is rewritten after each case, so an interrupted run keeps its partial results.

**Provider errors and quotas.** A case that ends in a transient provider error (503, 429, UNAVAILABLE) is re-run
up to `--retries` times with exponential backoff. Verdicts are never re-run, and each case's trace records its
attempts. If a case is still rate-limited (429) after every retry, the quota is treated as exhausted: the run
drops that case, saves what it finished, prints `Completed X/N cases; re-run with --resume after quota reset`,
and exits 0. `--resume` reloads `<tag>.json`, keeps finished rows, re-runs rows that ended in a provider error
plus the cases that never started, and recomputes the metrics over everything. It refuses an artifact from a
different manifest. If the Kestrel commit changed between sessions, it warns and records both commits.

## Local fixtures (`kestrel-local-v1`)

Each case is a tiny self-contained Python repository with a single PR. `main` is the BASE commit and one
feature branch is the HEAD commit, whose message is the PR title and body. The manifest's `repo_url`
(`https://github.com/kestrel-fixtures/<name>`) is only an identifier and is never contacted. For a case with
`local_fixture_dir` (relative to the manifest's directory), the adapter swaps in `LocalGitClient` for that run.
That client serves PR metadata, unified-diff patches, file contents, the tree, and a `git archive` tarball, so the
context agent and verifier run their normal code on local data.

- **Reproducible SHAs.** Commits use pinned author, committer, and dates, and run with no system or global git
  config, no templates or hooks, and `core.autocrlf=false`. Running the builder without `--write-manifest` fails
  if any built SHA differs from the frozen manifest. The unit tests rebuild every fixture into a temp directory
  and assert the same thing.
- **Verified labels.** Each spec has a hidden oracle. It lives in the builder, not in the fixture, so the LLM
  never sees it. For REGRESSION cases it passes on BASE and fails on HEAD. For CLEAN cases it passes on both.
  The fixture's own `tests/` pass on both, so each regression gets past the existing tests, as real ones do.
- **Coverage.** Regressions: 3 `null_boundary`, 3 `off_by_one`, 2 `type_coercion`, 2 `exception_handling`,
  2 `state_invariant`. Clean: 8 `clean_refactor`. Most clean PRs change the same repository and BASE commit as
  one of the regressions, so precision is measured on the same code as recall.
- **Changing the suite.** Edit `SPECS` in the builder, run it with `--write-manifest` (it refuses while any
  label fails), and bump `MANIFEST_VERSION`. Results are only comparable across runs that share a manifest SHA-256.

## GitHub dataset (`kestrel-regression-v1`)

**Regressions (12).** Each one is a merged PR that a later upstream issue, fix PR, or fix commit names as the
cause of a bug. The `evidence` field links to those sources. `target_symbol` names the function or class where
the bug lives.

**Clean (8).** Mostly the upstream *fixes* for the regressions above, plus one performance refactor. Each has
its own upstream tests and no later report of a regression. Pairing a regression with its fix checks precision
on the same code that recall is measured on.

**Freezing.** `base_sha` and `head_sha` are copied from the GitHub pulls API (`.base.sha`, `.head.sha`), and on
the `frozen_at` date each one was confirmed to resolve through the commits API. Kestrel resolves the PR live, so
the harness compares the SHAs it actually analyzed with the frozen ones. Any difference makes the case
`INCONCLUSIVE (sha_drift)` instead of scoring a different diff. The report records the manifest's SHA-256 and
the Kestrel commit (marked `+dirty` if `backend/app` has uncommitted changes).

## Scoring

| Verdict | Rule |
| --- | --- |
| `REGRESSION` | At least one sandbox-verified finding |
| `CLEAN` | No verified finding, and at least one test ran to a decisive result (it passed, or failed in product code) |
| `INCONCLUSIVE` | A pipeline error or timeout, SHA drift, or a "clean" result with no decisive execution behind it |

`TP` / `FN` apply to expected REGRESSION cases, and `FP` / `TN` to expected CLEAN cases. An INCONCLUSIVE run is
classified `INCONCLUSIVE`.

| Metric | Formula |
| --- | --- |
| Precision | TP / (TP + FP) |
| Recall | TP / all REGRESSION cases. An inconclusive regression counts as a miss |
| F1 | 2PR / (P + R) |
| False-positive rate | FP / (FP + TN) |
| Inconclusive rate | INCONCLUSIVE / total |
| Symbol localization accuracy | TPs where a verified finding targets `target_symbol`'s file and a related symbol (dotted prefix or same trailing name) / TP |
| Median latency | Median wall time per case |
| Cost (estimate) | input tokens × input price + output tokens × output price + verifier wall time × sandbox price |

A metric whose denominator is zero is reported as `n/a`, not as 0 or 100%.

Each case in the JSON artifact also records `hypotheses_generated` (tests the LLM proposed),
`tests_synthesized` (tests that passed normalization), `tests_executed` (tests with a sandbox proof),
`verified_findings`, and a `trace` block. The trace holds the run id, model, token counts, latency per node,
discard reasons, the SHAs the run observed, and a trimmed event log.

## Adding GitHub cases

1. Find a merged PR whose bug is named by a later upstream fix, issue, or revert. Prefer pure-Python logic that
   a unit test can reach.
2. Read `.base.sha` and `.head.sha` from `gh api repos/<owner>/<repo>/pulls/<n>`, and check both with
   `gh api repos/<owner>/<repo>/commits/<sha>`.
3. Append the case with the next `PR-NNN` id, put the links in `evidence`, and bump `version`. Never edit a
   frozen case in place. Results are only comparable across runs that use the same manifest SHA-256.
