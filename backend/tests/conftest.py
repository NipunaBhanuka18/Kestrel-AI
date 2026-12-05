import os

# Must be set before app modules read settings. Explicit blanks override any developer `.env`
# so tests are hermetic: no real GitHub/Gemini/E2B keys, no Supabase, no artificial delays.
os.environ["AGENT_SIMULATION_DELAY"] = "0"
os.environ["ENVIRONMENT"] = "test"
for _key in (
    "GITHUB_TOKEN", "GEMINI_API_KEY", "GOOGLE_API_KEY", "E2B_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
    "SUPABASE_URL", "SUPABASE_SERVICE_KEY", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY",
):
    os.environ[_key] = ""

from collections.abc import AsyncIterator, Iterator  # noqa: E402

import pytest  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402

from app.core.cache import get_diff_cache  # noqa: E402
from app.main import app  # noqa: E402
from app.tools import github_mcp, llm, sandbox_runner  # noqa: E402
from tests.fakes import FakeChatModel, FakeE2B, FakeGitHub, default_plan, tarball_override  # noqa: E402


@pytest.fixture(autouse=True)
def fake_github(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGitHub]:
    """Route every GitHub call in every test to the offline fixture repository."""
    fake = FakeGitHub()
    fake.overrides.append(tarball_override())
    monkeypatch.setattr(
        github_mcp,
        "get_github_client",
        lambda: github_mcp.GitHubMCPClient(transport=fake.transport, retry_base_delay=0),
    )
    get_diff_cache.cache_clear()
    yield fake
    get_diff_cache.cache_clear()


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch: pytest.MonkeyPatch) -> FakeChatModel:
    """Gemini stand-in behind the real GeminiBreakerLLM wrapper. Tests may replace `.parsed` / `.raw_text`."""
    chat = FakeChatModel(default_plan())
    monkeypatch.setattr(llm, "get_breaker_llm", lambda: llm.GeminiBreakerLLM(chat_model=chat))
    return chat


@pytest.fixture(autouse=True)
def fake_e2b(monkeypatch: pytest.MonkeyPatch) -> FakeE2B:
    """E2B AsyncSandbox stand-in behind the real E2BSandboxRunner."""
    factory = FakeE2B()
    monkeypatch.setattr(
        sandbox_runner, "get_sandbox_runner", lambda: sandbox_runner.E2BSandboxRunner(sandbox_factory=factory)
    )
    return factory


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
