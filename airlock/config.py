"""Runtime configuration from environment variables."""
import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    # Production database. Airlock's own bookkeeping lives in schema "airlock".
    database_url: str = os.getenv("DATABASE_URL", "postgresql://postgres@localhost/airlock")
    data_schema: str = os.getenv("DATA_SCHEMA", "shop")
    policy_file: str = os.getenv("POLICY_FILE", "policies/shop.yaml")
    gemini_api_key: str | None = os.getenv("GEMINI_API_KEY") or None
    gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")
    gemini_fallback_model: str = os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.5-flash-lite")
    gemini_thinking: str = os.getenv("GEMINI_THINKING", "low")
    # Neon branching (optional). Without it, the schema-clone provider is used.
    neon_api_key: str | None = os.getenv("NEON_API_KEY") or None
    neon_project_id: str | None = os.getenv("NEON_PROJECT_ID") or None
    neon_parent_branch_id: str | None = os.getenv("NEON_PARENT_BRANCH_ID") or None
    neon_database: str = os.getenv("NEON_DATABASE", "neondb")
    neon_role: str = os.getenv("NEON_ROLE", "neondb_owner")
    max_concurrent_tasks: int = int(os.getenv("MAX_CONCURRENT_TASKS", "3"))
    branch_ttl_minutes: int = int(os.getenv("BRANCH_TTL_MINUTES", "15"))
    max_attempts: int = int(os.getenv("MAX_ATTEMPTS", "3"))  # first try + 2 retries
    max_tool_calls: int = int(os.getenv("MAX_TOOL_CALLS", "12"))
    statement_timeout_ms: int = int(os.getenv("STATEMENT_TIMEOUT_MS", "5000"))
    seed: int = int(os.getenv("SEED", "42"))


settings = Settings()
