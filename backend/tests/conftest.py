import os

# Must be set before app modules read settings. Explicit blanks override any developer `.env`
# so tests are hermetic: no real GitHub token, no Supabase, no artificial delays.
os.environ["AGENT_SIMULATION_DELAY"] = "0"
os.environ["ENVIRONMENT"] = "test"
for _key in ("GITHUB_TOKEN", "SUPABASE_URL", "SUPABASE_SERVICE_KEY", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
    os.environ[_key] = ""

from collections.abc import AsyncIterator, Iterator  # noqa: E402

import pytest  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402

from app.core.cache import get_diff_cache  # noqa: E402
from app.main import app  # noqa: E402
from app.tools import github_mcp  # noqa: E402
from tests.fakes import FakeGitHub  # noqa: E402


@pytest.fixture(autouse=True)
def fake_github(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGitHub]:
    """Route every GitHub call in every test to the offline fixture repository."""
    fake = FakeGitHub()
    monkeypatch.setattr(
        github_mcp,
        "get_github_client",
        lambda: github_mcp.GitHubMCPClient(transport=fake.transport, retry_base_delay=0),
    )
    get_diff_cache.cache_clear()
    yield fake
    get_diff_cache.cache_clear()


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
