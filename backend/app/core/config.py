"""Application settings. All secrets come from the environment / `.env` — never hardcode them."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- App ---
    app_name: str = "Kestrel"
    environment: Literal["development", "staging", "production", "test"] = "development"
    api_v1_prefix: str = "/api/v1"
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:3000"])
    max_concurrent_runs: int = Field(default=4, ge=1)  # each run may hold a Gemini call + an E2B microVM
    hitl_pending_ttl_seconds: int = Field(default=24 * 3600, gt=0)  # paused runs awaiting approval

    # --- LLM providers ---
    # Google Gemini is the primary engine. GOOGLE_API_KEY is accepted as a fallback name.
    gemini_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("GEMINI_API_KEY", "GOOGLE_API_KEY", "gemini_api_key")
    )
    # gemini-2.5-* is no longer offered to new API keys; 3.6-flash is the verified default. Override via GEMINI_MODEL.
    gemini_model: str = "gemini-3.6-flash"
    gemini_temperature: float | None = Field(default=None, ge=0.0, le=2.0)  # None = model default (3.x fixes sampling)
    gemini_timeout_seconds: float = Field(default=120.0, gt=0)
    # Kept optional for backward compatibility / future provider switching.
    openai_api_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None

    # --- Breaker agent ---
    breaker_max_tests: int = Field(default=5, ge=1, le=10)
    breaker_prompt_char_budget: int = Field(default=150_000, gt=0)  # PR context sent to the LLM

    # --- GitHub ---
    github_token: SecretStr | None = None
    github_api_url: str = "https://api.github.com"
    github_request_timeout_seconds: float = Field(default=20.0, gt=0)
    github_max_retries: int = Field(default=2, ge=0)
    github_max_file_bytes: int = Field(default=250 * 1024, gt=0)  # skip larger files
    github_max_content_files: int = Field(default=25, gt=0)  # changed files whose content we fetch
    github_fetch_concurrency: int = Field(default=6, gt=0)

    # --- Impact context ---
    context_max_related_files: int = Field(default=5, ge=0)
    context_related_char_budget: int = Field(default=60_000, gt=0)  # total chars across related files
    diff_cache_ttl_seconds: int = Field(default=3600, gt=0)
    diff_cache_max_entries: int = Field(default=256, gt=0)

    # --- Sandbox (E2B) ---
    e2b_api_key: SecretStr | None = None
    e2b_template: str | None = None  # None = E2B's default code-interpreter template
    sandbox_test_timeout_seconds: float = Field(default=30.0, gt=0)  # per test execution
    sandbox_setup_timeout_seconds: float = Field(default=180.0, gt=0)  # per setup command (pip/npm)
    sandbox_lifetime_seconds: int = Field(default=600, gt=0)  # hard cap: E2B kills the VM after this
    sandbox_max_snapshot_bytes: int = Field(default=40 * 1024 * 1024, gt=0)  # repo tarball upload cap
    sandbox_max_output_chars: int = Field(default=20_000, gt=0)  # stdout/stderr kept per run
    # Run every test in a loopback-only network namespace (verified by a probe; fail closed). Disable only for local debugging.
    sandbox_network_isolation: bool = True
    verifier_determinism_reruns: int = Field(default=1, ge=1, le=5)
    verifier_base_check: bool = True  # re-run failing tests against the base branch

    # --- Supabase / Postgres ---
    supabase_url: str | None = None
    supabase_service_key: SecretStr | None = None
    database_url: str | None = None

    # --- Langfuse ---
    langfuse_public_key: SecretStr | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_host: str = "https://cloud.langfuse.com"

    @field_validator(
        "gemini_api_key",
        "openai_api_key",
        "anthropic_api_key",
        "github_token",
        "e2b_api_key",
        "supabase_url",
        "supabase_service_key",
        "database_url",
        "langfuse_public_key",
        "langfuse_secret_key",
        mode="before",
    )
    @classmethod
    def _blank_is_unset(cls, v: object) -> object:
        """`KEY=` lines copied from .env.example must mean "not configured", not an empty secret."""
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @property
    def gemini_enabled(self) -> bool:
        return self.gemini_api_key is not None

    @property
    def e2b_enabled(self) -> bool:
        return self.e2b_api_key is not None

    @property
    def langfuse_enabled(self) -> bool:
        return self.langfuse_public_key is not None and self.langfuse_secret_key is not None

    @property
    def supabase_enabled(self) -> bool:
        return self.supabase_url is not None and self.supabase_service_key is not None


@lru_cache
def get_settings() -> Settings:
    return Settings()
