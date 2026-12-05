"""Application settings. All secrets come from the environment / `.env` — never hardcode them."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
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

    @property
    def langfuse_enabled(self) -> bool:
        return self.langfuse_public_key is not None and self.langfuse_secret_key is not None

    @property
    def supabase_enabled(self) -> bool:
        return self.supabase_url is not None and self.supabase_service_key is not None


@lru_cache
def get_settings() -> Settings:
    return Settings()
