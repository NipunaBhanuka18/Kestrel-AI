"""Phase 1: GitHub ingestion, AST impact analysis, diff cache, and the ContextAgent end to end."""

from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest
from httpx import AsyncClient

from app.core.cache import DiffCache, DiffCacheKey, InMemoryTTLCache, SupabaseDiffCache
from app.core.config import Settings
from app.graph import runner
from app.schemas.github import RepoTree, TreeEntry
from app.schemas.pr_schema import AgentEvent, AgentEventType, ChangedFile, DiffContext, LineRange, PRInput, parse_pr_url
from app.tools.ast_analyzer import (
    changed_line_ranges,
    detect_language,
    discover_related_files,
    extract_js_symbols,
    extract_python_symbols,
    find_related_candidates,
    mask_js_source,
    parse_hunks,
    resolve_modified_symbols,
)
from app.tools.github_mcp import (
    GitHubAuthError,
    GitHubError,
    GitHubMCPClient,
    GitHubNotFoundError,
    GitHubRateLimitError,
    GitHubUnavailableError,
)
from tests.fakes import (
    BASE_SHA,
    CART_PATCH,
    CART_TS,
    DISCOUNTS_PATCH,
    DISCOUNTS_PY,
    HEAD_SHA,
    NUMBER,
    OWNER,
    PR_META,
    REPO,
    FakeGitHub,
    FakeSupabase,
    json_response,
)

PR_URL = f"https://github.com/{OWNER}/{REPO}/pull/{NUMBER}"


def _client(fake: FakeGitHub, **settings: object) -> GitHubMCPClient:
    s = Settings(_env_file=None, **settings)  # type: ignore[arg-type]
    return GitHubMCPClient(s, transport=fake.transport, retry_base_delay=0)


def _ctx(**over: object) -> DiffContext:
    base: dict[str, object] = dict(owner=OWNER, repo=REPO, number=NUMBER, title="t", author="a",
                                   base_ref="main", base_sha=BASE_SHA, head_ref="f", head_sha=HEAD_SHA)
    return DiffContext.model_validate({**base, **over})


# ---------------------------------------------------------------------------
# PR URL parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/acme/api/pull/42",
        "https://github.com/acme/api/pull/42/",
        "https://github.com/acme/api/pull/42/files",
        "https://github.com/acme/api/pull/42/commits/abc123",
        "http://www.github.com/acme/api/pull/42?diff=split#discussion_r1",
        "  https://github.com/acme/api/pull/42  ",
    ],
)
def test_pr_url_variants_normalize(url: str) -> None:
    pr = PRInput(pr_url=url)
    assert pr.pr_url == "https://github.com/acme/api/pull/42"
    assert (pr.owner, pr.repo, pr.number, pr.full_name) == ("acme", "api", 42, "acme/api")


def test_pr_url_with_dots_in_repo() -> None:
    assert parse_pr_url("https://github.com/my-org/my.repo_v2/pull/7") == ("my-org", "my.repo_v2", 7)


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/acme/api/issues/42",
        "https://github.com/acme/api/pull/0",
        "https://github.com/acme/api/pull/abc",
        "https://github.com/-acme/api/pull/1",
        "https://github.com/acme/pull/42",
        "https://gitlab.com/acme/api/pull/42",
        "https://github.com.evil.io/acme/api/pull/42",
        "github.com/acme/api/pull/42",
    ],
)
def test_pr_url_rejects_invalid(url: str) -> None:
    with pytest.raises(ValueError):
        PRInput(pr_url=url)


# ---------------------------------------------------------------------------
# GitHub API mapping (mocked transport)
# ---------------------------------------------------------------------------


async def test_get_pull_request_maps_metadata(fake_github: FakeGitHub) -> None:
    async with _client(fake_github) as gh:
        meta = await gh.get_pull_request(OWNER, REPO, NUMBER)
    assert meta.title == PR_META["title"]
    assert meta.body == "Normalizes codes before lookup."
    assert (meta.author, meta.state) == ("octocat", "open")
    assert (meta.base_ref, meta.base_sha, meta.head_ref, meta.head_sha) == (
        "main", BASE_SHA, "feat/discount-codes", HEAD_SHA)


async def test_merged_pr_state(fake_github: FakeGitHub) -> None:
    fake_github.extra_prs[7] = ({**PR_META, "number": 7, "state": "closed", "merged": True}, [])
    async with _client(fake_github) as gh:
        assert (await gh.get_pull_request(OWNER, REPO, 7)).state == "merged"


async def test_auth_header_only_when_token_set(fake_github: FakeGitHub) -> None:
    async with _client(fake_github, github_token="ghp_test") as gh:
        assert gh.authenticated
        await gh.get_pull_request(OWNER, REPO, NUMBER)
    async with _client(fake_github, github_token="") as gh:
        assert not gh.authenticated
        await gh.get_pull_request(OWNER, REPO, NUMBER)
    first, second = fake_github.requests
    assert first.headers["authorization"] == "Bearer ghp_test"
    assert "authorization" not in second.headers
    assert first.headers["x-github-api-version"] == "2022-11-28"


async def test_pull_request_files_paginates(fake_github: FakeGitHub) -> None:
    many = [{"filename": f"f{i}.py", "status": "added", "additions": 1, "deletions": 0} for i in range(150)]
    fake_github.extra_prs[99] = ({**PR_META, "number": 99}, many)
    async with _client(fake_github) as gh:
        files = await gh.get_pull_request_files(OWNER, REPO, 99)
    assert [f.filename for f in files] == [f"f{i}.py" for i in range(150)]
    pages = [r.url.params["page"] for r in fake_github.requests]
    assert pages == ["1", "2"]


async def test_get_file_contents_decodes_and_skips(fake_github: FakeGitHub) -> None:
    async with _client(fake_github, github_max_file_bytes=200) as gh:
        ok = await gh.get_file_contents(OWNER, REPO, "billing/models.py", HEAD_SHA)
        too_large = await gh.get_file_contents(OWNER, REPO, "billing/discounts.py", HEAD_SHA)
        missing = await gh.get_file_contents(OWNER, REPO, "nope.py", HEAD_SHA)
        png = await gh.get_file_contents(OWNER, REPO, "assets/logo.png", HEAD_SHA)
    assert ok.content is not None and ok.content.startswith("from dataclasses import dataclass")
    assert ok.skipped_reason is None
    assert too_large.content is None and too_large.skipped_reason == "too_large"
    assert missing.skipped_reason == "not_found"
    assert png.skipped_reason == "binary"
    assert not any("logo.png" in p for p in fake_github.paths())  # skipped by extension, never fetched


async def test_binary_content_detected_by_null_bytes(fake_github: FakeGitHub) -> None:
    import base64

    def binary(req: httpx.Request) -> httpx.Response | None:
        if req.url.path.endswith("/contents/data.py"):
            return json_response(200, {"type": "file", "size": 6, "encoding": "base64",
                                       "content": base64.b64encode(b"ab\x00cd\x01").decode()})
        return None

    fake_github.overrides.append(binary)
    async with _client(fake_github) as gh:
        fc = await gh.get_file_contents(OWNER, REPO, "data.py", HEAD_SHA)
    assert fc.skipped_reason == "binary" and fc.content is None


async def test_fetch_changed_files_builds_changed_files(fake_github: FakeGitHub) -> None:
    async with _client(fake_github) as gh:
        meta = await gh.get_pull_request(OWNER, REPO, NUMBER)
        files = {f.path: f for f in await gh.fetch_changed_files(meta, include_base_content=True)}

    py = files["billing/discounts.py"]
    assert py.language == "python" and py.full_content == DISCOUNTS_PY
    assert py.base_content is not None and "code.upper()" not in py.base_content
    assert py.changed_lines == [LineRange(start=12, end=13), LineRange(start=16, end=17)]
    assert py.raw_url and py.raw_url.endswith("billing/discounts.py")

    assert files["web/src/cart.ts"].language == "typescript"
    assert files["assets/logo.png"].content_skipped_reason == "binary"
    removed = files["docs/notes.md"]
    assert removed.status == "removed" and removed.content_skipped_reason == "removed"
    assert removed.full_content is None


async def test_content_fetch_limit(fake_github: FakeGitHub) -> None:
    async with _client(fake_github, github_max_content_files=1) as gh:
        meta = await gh.get_pull_request(OWNER, REPO, NUMBER)
        files = {f.path: f for f in await gh.fetch_changed_files(meta)}
    # code files are prioritized by change size: cart.ts (+4/-1) beats discounts.py (+2/-2)
    assert files["web/src/cart.ts"].full_content is not None
    assert files["billing/discounts.py"].content_skipped_reason == "limit"


# ---------------------------------------------------------------------------
# GitHub errors
# ---------------------------------------------------------------------------


def _on(path_suffix: str, *responses: httpx.Response):  # type: ignore[no-untyped-def]
    queue = list(responses)

    def override(req: httpx.Request) -> httpx.Response | None:
        if req.url.path.endswith(path_suffix) and queue:
            return queue.pop(0)
        return None

    return override


async def test_404_explains_private_repo_without_token(fake_github: FakeGitHub) -> None:
    async with _client(fake_github) as gh:
        with pytest.raises(GitHubNotFoundError) as exc:
            await gh.get_pull_request(OWNER, REPO, 404404)
    assert exc.value.status_code == 404
    assert "private" in str(exc.value) and "GITHUB_TOKEN" in str(exc.value)


async def test_404_with_token_mentions_access(fake_github: FakeGitHub) -> None:
    async with _client(fake_github, github_token="ghp_x") as gh:
        with pytest.raises(GitHubNotFoundError, match="has access"):
            await gh.get_pull_request(OWNER, REPO, 404404)


async def test_primary_rate_limit(fake_github: FakeGitHub) -> None:
    fake_github.overrides.append(_on(f"/pulls/{NUMBER}", json_response(
        403, {"message": "API rate limit exceeded for 1.2.3.4."},
        {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "9999999999"})))
    async with _client(fake_github) as gh:
        with pytest.raises(GitHubRateLimitError) as exc:
            await gh.get_pull_request(OWNER, REPO, NUMBER)
    assert exc.value.status_code == 403 and exc.value.retry_after and exc.value.retry_after > 60
    assert "rate limit" in str(exc.value) and "GITHUB_TOKEN" in str(exc.value)


async def test_secondary_rate_limit_short_retry_after_is_retried(fake_github: FakeGitHub) -> None:
    fake_github.overrides.append(_on(f"/pulls/{NUMBER}", json_response(
        429, {"message": "You have exceeded a secondary rate limit"}, {"retry-after": "0"})))
    async with _client(fake_github) as gh:
        meta = await gh.get_pull_request(OWNER, REPO, NUMBER)
    assert meta.number == NUMBER and len(fake_github.requests) == 2


async def test_401_bad_token(fake_github: FakeGitHub) -> None:
    fake_github.overrides.append(_on(f"/pulls/{NUMBER}", json_response(401, {"message": "Bad credentials"})))
    async with _client(fake_github, github_token="ghp_bad") as gh:
        with pytest.raises(GitHubAuthError, match="invalid or expired"):
            await gh.get_pull_request(OWNER, REPO, NUMBER)


async def test_403_forbidden_private_repo(fake_github: FakeGitHub) -> None:
    fake_github.overrides.append(_on(f"/pulls/{NUMBER}", json_response(
        403, {"message": "Resource not accessible by personal access token"})))
    async with _client(fake_github, github_token="ghp_x") as gh:
        with pytest.raises(GitHubAuthError, match="forbidden"):
            await gh.get_pull_request(OWNER, REPO, NUMBER)


async def test_5xx_is_retried_then_succeeds(fake_github: FakeGitHub) -> None:
    fake_github.overrides.append(_on(f"/pulls/{NUMBER}", json_response(502, {}), json_response(503, {})))
    async with _client(fake_github, github_max_retries=2) as gh:
        assert (await gh.get_pull_request(OWNER, REPO, NUMBER)).number == NUMBER
    assert len(fake_github.requests) == 3


async def test_5xx_exhausts_retries(fake_github: FakeGitHub) -> None:
    fake_github.overrides.append(_on(f"/pulls/{NUMBER}", *[json_response(500, {})] * 3))
    async with _client(fake_github, github_max_retries=2) as gh:
        with pytest.raises(GitHubError, match="500"):
            await gh.get_pull_request(OWNER, REPO, NUMBER)


async def test_network_failure_maps_to_unavailable(fake_github: FakeGitHub) -> None:
    def boom(req: httpx.Request) -> httpx.Response | None:
        raise httpx.ConnectError("connection refused", request=req)

    fake_github.overrides.append(boom)
    async with _client(fake_github, github_max_retries=1) as gh:
        with pytest.raises(GitHubUnavailableError, match="Could not reach"):
            await gh.get_pull_request(OWNER, REPO, NUMBER)
    assert len(fake_github.requests) == 2


# ---------------------------------------------------------------------------
# Hunk parsing & symbol extraction
# ---------------------------------------------------------------------------


def test_parse_hunks_headers_and_lines() -> None:
    hunks = parse_hunks(DISCOUNTS_PATCH)
    assert [(h.old_start, h.old_count, h.new_start, h.new_count) for h in hunks] == [(10, 7, 10, 7), (17, 2, 17, 2)]
    assert hunks[0].added == (13,) and hunks[0].deletion_anchors == (12,)
    assert hunks[1].added == (17,) and hunks[1].deletion_anchors == (16,)


def test_parse_hunks_edge_cases() -> None:
    assert parse_hunks(None) == [] and parse_hunks("") == []
    new_file = "@@ -0,0 +1,3 @@\n+a\n+b\n+c\n\\ No newline at end of file"
    assert changed_line_ranges(new_file) == [LineRange(start=1, end=3)]
    single = "@@ -5 +5 @@\n-x\n+y"  # counts omitted => 1
    h = parse_hunks(single)[0]
    assert (h.old_count, h.new_count, h.added) == (1, 1, (5,))


def test_changed_line_ranges_typescript_patch() -> None:
    assert changed_line_ranges(CART_PATCH) == [LineRange(start=13, end=15), LineRange(start=19, end=20)]


def test_python_symbols_decorators_nesting_async() -> None:
    src = (
        "import functools\n"          # 1
        "\n"                          # 2
        "@functools.cache\n"          # 3
        "def top():\n"                # 4
        "    def inner():\n"          # 5
        "        return 1\n"          # 6
        "    return inner()\n"        # 7
        "\n"                          # 8
        "class Svc:\n"                # 9
        "    @property\n"             # 10
        "    def name(self):\n"       # 11
        "        return 'x'\n"        # 12
        "\n"                          # 13
        "    async def run(self):\n"  # 14
        "        pass\n"              # 15
        "if True:\n"                  # 16
        "    def guarded():\n"        # 17
        "        pass\n"              # 18
    )
    syms = {s.qualified_name: s for s in extract_python_symbols(src)}
    assert (syms["top"].start, syms["top"].end, syms["top"].kind) == (3, 7, "function")
    assert syms["top.inner"].kind == "function"
    assert (syms["Svc.name"].start, syms["Svc.name"].kind) == (10, "method")
    assert syms["Svc.run"].kind == "method" and syms["Svc"].kind == "class"
    assert "guarded" in syms
    assert extract_python_symbols("def broken(:\n") == []


def test_resolve_modified_python_symbols_innermost() -> None:
    f = ChangedFile(path="billing/discounts.py", language="python", full_content=DISCOUNTS_PY,
                    changed_lines=changed_line_ranges(DISCOUNTS_PATCH))
    syms = resolve_modified_symbols([f])
    assert [(s.qualified_name, s.kind, s.changed_lines) for s in syms] == [
        ("DiscountEngine.rate_for", "method", [LineRange(start=12, end=13)]),
        ("apply_discount", "function", [LineRange(start=16, end=17)]),
    ]


def test_mask_js_source_preserves_layout() -> None:
    masked = mask_js_source(CART_TS)
    assert len(masked) == len(CART_TS) and masked.count("\n") == CART_TS.count("\n")
    assert "braces" not in masked and "VIP" not in masked and "${code}" not in masked


def test_js_symbol_extraction() -> None:
    syms = {s.qualified_name: s for s in extract_js_symbols(CART_TS)}
    assert (syms["Cart"].start, syms["Cart"].end, syms["Cart"].kind) == (4, 18, "class")
    assert (syms["Cart.total"].start, syms["Cart.total"].end) == (7, 9)
    assert (syms["Cart.applyCode"].start, syms["Cart.applyCode"].end, syms["Cart.applyCode"].kind) == (
        11, 17, "method")
    assert (syms["formatPrice"].start, syms["formatPrice"].end) == (20, 20)
    assert (syms["describe"].start, syms["describe"].end) == (22, 24)
    assert "if" not in syms and not any(k.endswith(".if") for k in syms)


def test_js_function_expression_and_arrow_block() -> None:
    src = "const a = function (x) {\n  return x;\n};\nlet b = async (y) => {\n  await y;\n};\n"
    syms = {s.name: (s.start, s.end) for s in extract_js_symbols(src)}
    assert syms == {"a": (1, 3), "b": (4, 6)}


def test_resolve_modified_ts_symbols() -> None:
    f = ChangedFile(path="web/src/cart.ts", language="typescript", full_content=CART_TS,
                    changed_lines=changed_line_ranges(CART_PATCH))
    assert [s.qualified_name for s in resolve_modified_symbols([f])] == ["Cart.applyCode", "formatPrice"]


def test_detect_language() -> None:
    assert detect_language("a/b.py") == "python"
    assert detect_language("x.tsx") == "typescript" and detect_language("x.mjs") == "javascript"
    assert detect_language("vendor/lib.min.js") == "other" and detect_language("types.d.ts") == "other"
    assert detect_language("README.md") == "other"


# ---------------------------------------------------------------------------
# Related-file discovery
# ---------------------------------------------------------------------------


def _changed_fixture_files() -> list[ChangedFile]:
    return [
        ChangedFile(path="billing/discounts.py", language="python", full_content=DISCOUNTS_PY,
                    changed_lines=changed_line_ranges(DISCOUNTS_PATCH)),
        ChangedFile(path="web/src/cart.ts", language="typescript", full_content=CART_TS,
                    changed_lines=changed_line_ranges(CART_PATCH)),
    ]


def test_find_related_candidates_ranking() -> None:
    from tests.fakes import TREE_SIZES

    tree = RepoTree(sha=HEAD_SHA, entries=[TreeEntry(path=p, size=s) for p, s in TREE_SIZES.items()])
    cands = {c.path: c for c in find_related_candidates(_changed_fixture_files(), tree, 250 * 1024)}

    assert cands["web/src/cart.test.ts"].reason == "test" and cands["web/src/cart.test.ts"].score == 3.5
    assert cands["tests/test_discounts.py"].reason == "test"
    assert cands["billing/models.py"].reason == "imported_module"
    assert cands["web/src/money.ts"].reason == "imported_module"
    assert cands["billing/checkout.py"].reason == "caller" and cands["billing/checkout.py"].needs_verification
    # never candidates: changed files, oversized, vendored, non-code
    for excluded in ("billing/discounts.py", "billing/huge.py", "node_modules/lib/index.js", "assets/logo.png"):
        assert excluded not in cands
    ordered = list(cands)
    assert ordered.index("web/src/cart.test.ts") < ordered.index("billing/models.py") < ordered.index(
        "billing/checkout.py")


async def test_discover_related_files_limit_5(fake_github: FakeGitHub) -> None:
    files = _changed_fixture_files()
    symbols = resolve_modified_symbols(files)
    async with _client(fake_github) as gh:
        related, truncated = await discover_related_files(gh, OWNER, REPO, HEAD_SHA, files, symbols,
                                                          Settings(_env_file=None))  # type: ignore[call-arg]
    by_path = {r.path: r for r in related}
    assert not truncated and len(related) == 5
    assert set(by_path) == {"web/src/cart.test.ts", "tests/test_discounts.py", "billing/models.py",
                            "web/src/money.ts", "billing/checkout.py"}
    assert by_path["billing/checkout.py"].referenced_symbols == ["apply_discount"]
    assert by_path["tests/test_discounts.py"].content.startswith("from billing.discounts")


async def test_discover_related_files_drops_unverified_callers(fake_github: FakeGitHub) -> None:
    files = _changed_fixture_files()
    s = Settings(_env_file=None, context_max_related_files=10)  # type: ignore[call-arg]
    async with _client(fake_github) as gh:
        related, _ = await discover_related_files(gh, OWNER, REPO, HEAD_SHA, files,
                                                  resolve_modified_symbols(files), s)
    paths = {r.path for r in related}
    assert {"billing/checkout.py", "web/src/checkout.ts"} <= paths
    assert "billing/invoice.py" not in paths and "billing/__init__.py" not in paths  # never reference the change


async def test_discover_related_files_char_budget(fake_github: FakeGitHub) -> None:
    files = _changed_fixture_files()
    s = Settings(_env_file=None, context_related_char_budget=100)  # type: ignore[call-arg]
    async with _client(fake_github) as gh:
        related, _ = await discover_related_files(gh, OWNER, REPO, HEAD_SHA, files,
                                                  resolve_modified_symbols(files), s)
    assert sum(len(r.content) for r in related) <= 100
    assert any(r.truncated for r in related)


async def test_discover_related_files_disabled(fake_github: FakeGitHub) -> None:
    s = Settings(_env_file=None, context_max_related_files=0)  # type: ignore[call-arg]
    async with _client(fake_github) as gh:
        assert await discover_related_files(gh, OWNER, REPO, HEAD_SHA, _changed_fixture_files(), [], s) == ([], False)
    assert fake_github.requests == []


# ---------------------------------------------------------------------------
# Diff cache
# ---------------------------------------------------------------------------

KEY = DiffCacheKey(f"{OWNER}/{REPO}", NUMBER, HEAD_SHA)


async def test_memory_cache_miss_then_hit_returns_copy() -> None:
    cache = DiffCache(InMemoryTTLCache(60, 10))
    assert await cache.get(KEY) is None
    await cache.set(KEY, _ctx(title="original"))
    hit = await cache.get(KEY)
    assert hit is not None and hit[1] == "memory" and hit[0].title == "original"
    hit[0].title = "mutated"
    again = await cache.get(KEY)
    assert again is not None and again[0].title == "original"


async def test_memory_cache_ttl_and_lru() -> None:
    now = [0.0]
    mem = InMemoryTTLCache(ttl_seconds=10, max_entries=2, clock=lambda: now[0])
    k2, k3 = KEY._replace(pr_number=2), KEY._replace(pr_number=3)
    await mem.set(KEY, _ctx())
    now[0] = 10.0
    assert await mem.get(KEY) is None  # expired exactly at TTL
    await mem.set(KEY, _ctx())
    await mem.set(k2, _ctx())
    await mem.get(KEY)  # KEY becomes most recently used
    await mem.set(k3, _ctx())  # evicts k2
    assert await mem.get(k2) is None and await mem.get(KEY) is not None and len(mem) == 2


async def test_supabase_tier_hit_populates_memory() -> None:
    db = FakeSupabase()

    async def factory() -> FakeSupabase:
        return db

    writer = DiffCache(InMemoryTTLCache(60, 10), SupabaseDiffCache(factory, 3600))
    await writer.set(KEY, _ctx(title="from-db"))
    row = db.tables["pr_diff_cache"][0]
    assert (row["repo_full_name"], row["pr_number"], row["head_sha"]) == (KEY.repo_full_name, NUMBER, HEAD_SHA)
    assert row["diff_context"]["title"] == "from-db"

    reader = DiffCache(InMemoryTTLCache(60, 10), SupabaseDiffCache(factory, 3600))  # fresh process, cold L1
    hit = await reader.get(KEY)
    assert hit is not None and hit[1] == "supabase" and hit[0].title == "from-db"
    second = await reader.get(KEY)
    assert second is not None and second[1] == "memory"


async def test_supabase_failures_degrade_to_memory() -> None:
    async def factory() -> FakeSupabase:
        return FakeSupabase(fail=True)

    cache = DiffCache(InMemoryTTLCache(60, 10), SupabaseDiffCache(factory, 3600))
    await cache.set(KEY, _ctx())  # must not raise
    hit = await cache.get(KEY)
    assert hit is not None and hit[1] == "memory"
    cold = DiffCache(InMemoryTTLCache(60, 10), SupabaseDiffCache(factory, 3600))
    assert await cold.get(KEY) is None  # L2 read error => miss, not exception


# ---------------------------------------------------------------------------
# ContextAgent end to end
# ---------------------------------------------------------------------------


async def _run() -> list[AgentEvent]:
    return [e async for e in runner.start_run(uuid4().hex, PRInput(pr_url=PR_URL))]


async def test_context_agent_end_to_end(fake_github: FakeGitHub) -> None:
    events = await _run()
    ctx_msgs = [e.message for e in events if e.agent == "context_agent"]
    assert ctx_msgs[0] == f"Fetching PR #{NUMBER} metadata and diff from {OWNER}/{REPO}..."
    assert any(m.startswith("Loaded 4 changed file(s) (+6 / −6); fetched content for 2") for m in ctx_msgs)
    assert "Resolved 4 modified symbol(s) across 2 file(s)" in ctx_msgs
    assert any(m.startswith("Fetched 5 caller/test file(s) for impact context") for m in ctx_msgs)

    completed = next(e for e in events if e.agent == "context_agent" and e.type == AgentEventType.NODE_COMPLETED)
    assert completed.data["modified_symbols"] == [
        "billing/discounts.py::DiscountEngine.rate_for",
        "billing/discounts.py::apply_discount",
        "web/src/cart.ts::Cart.applyCode",
        "web/src/cart.ts::formatPrice",
    ]
    assert completed.data["language"] == "typescript"  # cart.ts has the larger change
    # pipeline continues to the breaker with real context
    assert any(e.agent == "breaker_agent" and e.type == AgentEventType.NODE_STARTED for e in events)


async def test_context_agent_uses_diff_cache_on_rerun(fake_github: FakeGitHub) -> None:
    await _run()
    first_count = len(fake_github.requests)
    events = await _run()
    second = fake_github.paths()[first_count:]
    # Context phase on a cache hit: only metadata (to learn head_sha); no file list, contents, or tree.
    assert second[0] == f"/repos/{OWNER}/{REPO}/pulls/{NUMBER}"
    assert not any(p.endswith("/files") or "/git/trees/" in p for p in second)
    assert not any(p.endswith("/contents/billing/discounts.py") and "ref=" + HEAD_SHA in str(r.url)
                   for p, r in zip(second, fake_github.requests[first_count:], strict=True))
    assert any("Diff cache hit (memory)" in e.message for e in events)


async def test_context_agent_not_found_ends_run_cleanly(fake_github: FakeGitHub) -> None:
    events = [e async for e in runner.start_run(uuid4().hex,
                                                PRInput(pr_url=f"https://github.com/{OWNER}/{REPO}/pull/404"))]
    assert events[-1].type == AgentEventType.ERROR and events[-1].agent == "context_agent"
    assert "was not found" in events[-1].message and "GITHUB_TOKEN" in events[-1].message
    assert events[-1].data["error_type"] == "GitHubNotFoundError"
    assert not any(e.agent == "breaker_agent" for e in events)
    assert not any(e.type == AgentEventType.PIPELINE_COMPLETED for e in events)


async def test_rate_limit_streams_error_over_sse(fake_github: FakeGitHub, client: AsyncClient) -> None:
    fake_github.overrides.append(_on(f"/pulls/{NUMBER}", json_response(
        403, {"message": "API rate limit exceeded"}, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "9999999999"})))
    resp = await client.post("/api/v1/analyze", json={"pr_url": PR_URL + "/files"})
    assert resp.status_code == 200  # the server stays up; the failure is an event, not a 500
    events = [AgentEvent.model_validate(json.loads(line[5:])) for line in resp.text.splitlines()
              if line.startswith("data:")]
    assert events[-1].type == AgentEventType.ERROR
    assert events[-1].data["error_type"] == "GitHubRateLimitError"
    assert "rate limit" in events[-1].message


# ---------------------------------------------------------------------------
# Regressions found during live smoke testing
# ---------------------------------------------------------------------------


def test_private_module_tests_and_relative_package_imports() -> None:
    files = [ChangedFile(path="src/pkg/_compat.py", language="python",
                         full_content="from . import helpers\nfrom .core import run\n",
                         changed_lines=[LineRange(start=1, end=1)])]
    tree = RepoTree(sha=HEAD_SHA, entries=[TreeEntry(path=p, size=10) for p in (
        "src/pkg/__init__.py", "src/pkg/helpers.py", "src/pkg/core.py", "tests/test_compat.py")])
    cands = {c.path: c.reason for c in find_related_candidates(files, tree, 250 * 1024)}
    assert cands["tests/test_compat.py"] == "test"  # _compat.py -> test_compat.py
    assert cands["src/pkg/helpers.py"] == "imported_module"  # from . import helpers
    assert cands["src/pkg/core.py"] == "imported_module"  # from .core import run
    assert cands.get("src/pkg/__init__.py") != "imported_module"  # `from . import x` is not an __init__ import


async def test_hitl_resume_under_strict_checkpoint_deserialization(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Future LangGraph releases block unregistered checkpoint types; pause/resume must keep working."""
    from langgraph.checkpoint.serde import _msgpack

    from app.graph.workflow import get_graph
    from app.schemas.pr_schema import ApprovalDecision

    monkeypatch.setattr(_msgpack, "STRICT_MSGPACK_ENABLED", True)
    get_graph.cache_clear()
    try:
        run_id = uuid4().hex
        first = [e async for e in runner.start_run(run_id, PRInput(pr_url=PR_URL))]
        assert first[-1].type == AgentEventType.AWAITING_APPROVAL
        resumed = [e async for e in runner.resume_run(run_id, ApprovalDecision(approved=True))]
        assert resumed[-1].type == AgentEventType.PIPELINE_COMPLETED and resumed[-1].data["approved"] is True
        assert "unregistered type" not in caplog.text.lower()
    finally:
        get_graph.cache_clear()
