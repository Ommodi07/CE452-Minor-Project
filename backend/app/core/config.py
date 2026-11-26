from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BACKEND_ROOT / ".env", extra="ignore")

    app_name: str = "AI Research Analyst"
    environment: str = "development"

    # CORS
    frontend_origin: str = "http://localhost:3000"

    # LLM provider config.
    gemini_api_key: str | None = None
    default_model: str = "gemini-2.5-flash"
    embedding_model: str = "gemini-embedding-001"
    embedding_dimension: int = 256
    groq_api_key: str | None = None
    groq_model: str = "openai/gpt-oss-20b"

    # --- Free-tier rate-limit knobs (ProviderGateway) ---
    gemini_rpm: int = 15
    groq_rpm: int = 30
    gateway_max_concurrency: int = 3
    # Circuit-breaker: open after N consecutive failures, cooldown in seconds
    circuit_breaker_threshold: int = 3
    circuit_breaker_cooldown_seconds: float = 60.0
    # In-memory prompt cache
    prompt_cache_maxsize: int = 128
    prompt_cache_ttl_seconds: float = 300.0

    # Vector store
    chroma_path: str | None = None
    chroma_collection: str = "research_sources"

    # Graph run limits
    default_max_iterations: int = 2
    writer_timeout_seconds: float = 30.0
    planner_min_questions: int = 3
    planner_max_questions: int = 5

    # Persistence
    database_url: str | None = None
    database_connect_timeout_seconds: int = 5
    checkpoint_backend: Literal["auto", "sqlite", "postgres", "memory"] = "auto"
    checkpoint_db_path: str = "./data/checkpoints.sqlite"

    # Supabase Auth integration.
    supabase_url: str | None = None
    supabase_anon_key: str | None = None
    auth_redirect_url: str | None = None

settings = Settings()
