"""Application settings. All secrets come from the environment / `.env` — never hardcode them."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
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
    agent_simulation_delay: float = Field(default=0.6, ge=0.0)

    # --- LLM providers ---
    openai_api_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None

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

    # --- Sandbox ---
    e2b_api_key: SecretStr | None = None
    sandbox_timeout_seconds: int = Field(default=60, gt=0)

    # --- Supabase / Postgres ---
    supabase_url: str | None = None
    supabase_service_key: SecretStr | None = None
    database_url: str | None = None

    # --- Langfuse ---
    langfuse_public_key: SecretStr | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_host: str = "https://cloud.langfuse.com"

    @field_validator(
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
    def langfuse_enabled(self) -> bool:
        return self.langfuse_public_key is not None and self.langfuse_secret_key is not None

    @property
    def supabase_enabled(self) -> bool:
        return self.supabase_url is not None and self.supabase_service_key is not None


@lru_cache
def get_settings() -> Settings:
    return Settings()
