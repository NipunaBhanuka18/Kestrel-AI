"""ContextAgent — ingests a PR from GitHub and builds its impact context.

Flow: PR metadata → diff cache lookup (keyed by head SHA) → on miss: changed files + HEAD contents →
modified-symbol resolution (AST) → related tests/imports/callers → cache store.

GitHub failures (not found / private / rate limited / unreachable) end the run cleanly: an ``error``
event is streamed and ``state.error`` routes the graph to END. They never crash the server.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Final

from app.agents.events import emit
from app.core.cache import DiffCacheKey, get_diff_cache
from app.graph.state import KestrelGraphState
from app.schemas.github import PullRequestMeta
from app.schemas.pr_schema import AgentEventType, ChangedFile, DiffContext, Language
from app.tools import github_mcp
from app.tools.ast_analyzer import discover_related_files, resolve_modified_symbols
from app.tools.github_mcp import GitHubError

AGENT: Final = "context_agent"


async def context_agent(state: KestrelGraphState) -> dict[str, Any]:
    pr = state.pr
    run = state.run_id
    emit(run, AGENT, AgentEventType.NODE_STARTED, f"Fetching PR #{pr.number} metadata and diff from {pr.full_name}...")

    try:
        async with github_mcp.get_github_client() as gh:
            meta = await gh.get_pull_request(pr.owner, pr.repo, pr.number)
            emit(run, AGENT, AgentEventType.NODE_PROGRESS,
                 f'PR #{meta.number} "{meta.title}" by @{meta.author}: {meta.head_ref} → {meta.base_ref} '
                 f"@ {meta.head_sha[:7]}",
                 {"state": meta.state, "head_sha": meta.head_sha, "base_sha": meta.base_sha,
                  "authenticated": gh.authenticated})

            cache = get_diff_cache()
            key = DiffCacheKey(pr.full_name, pr.number, meta.head_sha)
            hit = await cache.get(key)
            if hit is not None:
                ctx, source = hit
                emit(run, AGENT, AgentEventType.NODE_PROGRESS,
                     f"Diff cache hit ({source}) for {meta.head_sha[:7]}: skipping file and tree fetch",
                     {"cache": source})
            else:
                ctx = await _build_context(gh, meta, run)
                await cache.set(key, ctx)
    except GitHubError as exc:
        emit(run, AGENT, AgentEventType.ERROR, str(exc),
             {"error_type": type(exc).__name__, "status_code": exc.status_code})
        return {"error": str(exc)}

    emit(run, AGENT, AgentEventType.NODE_COMPLETED,
         f"Context ready: {len(ctx.files)} file(s), {len(ctx.modified_symbols)} modified symbol(s), "
         f"{len(ctx.related_files)} related file(s)",
         {
             "title": ctx.title,
             "author": ctx.author,
             "language": ctx.language,
             "head_sha": ctx.head_sha,
             "files": [f.path for f in ctx.files],
             "modified_symbols": [f"{s.file_path}::{s.qualified_name}" for s in ctx.modified_symbols],
             "related_files": [{"path": r.path, "reason": r.reason} for r in ctx.related_files],
         })
    return {"diff_context": ctx}


async def _build_context(gh: github_mcp.GitHubMCPClient, meta: PullRequestMeta, run: str) -> DiffContext:
    files = await gh.fetch_changed_files(meta)
    adds = sum(f.additions for f in files)
    dels = sum(f.deletions for f in files)
    loaded = sum(1 for f in files if f.full_content is not None)
    skipped = Counter(f.content_skipped_reason for f in files if f.content_skipped_reason)
    skipped_note = (
        " (skipped: " + ", ".join(f"{n} {reason}" for reason, n in sorted(skipped.items())) + ")" if skipped else ""
    )
    emit(run, AGENT, AgentEventType.NODE_PROGRESS,
         f"Loaded {len(files)} changed file(s) (+{adds} / −{dels}); fetched content for {loaded}{skipped_note}",
         {"files": [{"path": f.path, "status": f.status, "language": f.language} for f in files],
          "skipped": dict(skipped)})

    symbols = resolve_modified_symbols(files)
    symbol_files = len({s.file_path for s in symbols})
    emit(run, AGENT, AgentEventType.NODE_PROGRESS,
         f"Resolved {len(symbols)} modified symbol(s) across {symbol_files} file(s)",
         {"symbols": [s.model_dump(mode="json", exclude={"changed_lines"}) for s in symbols]})

    related, tree_truncated = await discover_related_files(
        gh, meta.owner, meta.repo, meta.head_sha, files, symbols
    )
    by_reason = Counter(r.reason for r in related)
    detail = ", ".join(f"{n} {reason.replace('_', ' ')}" for reason, n in sorted(by_reason.items()))
    emit(run, AGENT, AgentEventType.NODE_PROGRESS,
         f"Fetched {len(related)} caller/test file(s) for impact context" + (f" ({detail})" if detail else ""),
         {"related_files": [{"path": r.path, "reason": r.reason, "referenced_symbols": r.referenced_symbols}
                            for r in related],
          "tree_truncated": tree_truncated})

    return DiffContext(
        owner=meta.owner,
        repo=meta.repo,
        number=meta.number,
        title=meta.title,
        body=meta.body,
        state=meta.state,
        author=meta.author,
        base_ref=meta.base_ref,
        base_sha=meta.base_sha,
        head_ref=meta.head_ref,
        head_sha=meta.head_sha,
        language=_dominant_language(files),
        files=files,
        modified_symbols=symbols,
        related_files=related,
    )


def _dominant_language(files: list[ChangedFile]) -> Language:
    weights: Counter[Language] = Counter()
    for f in files:
        if f.language != "other":
            weights[f.language] += f.additions + f.deletions + 1
    return weights.most_common(1)[0][0] if weights else "other"
