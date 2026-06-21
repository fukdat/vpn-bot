from __future__ import annotations

from enum import StrEnum
from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# telegram-ai-society/.env  (this file is src/config/settings.py -> parents[2])
ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


class LogLevel(StrEnum):
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"


class LLMProvider(StrEnum):
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    GROQ = "groq"


class Settings(BaseSettings):
    """Configuration loaded from environment / .env (never hardcode secrets)."""

    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "telegram-ai-society"
    environment: str = "production"
    log_level: LogLevel = LogLevel.INFO
    debug: bool = False

    # Telegram — only the bot tokens are strictly required to run.
    telegram_bot_tokens: list[SecretStr] = Field(default_factory=list)
    telegram_webhook_base_url: str = ""
    telegram_webhook_secret: SecretStr = SecretStr("")
    telegram_group_chat_id: int = 0

    redis_url: str = "redis://localhost:6379/0"
    postgres_dsn: str = "postgresql+asyncpg://society:society@localhost:5432/ai_society"

    llm_provider: LLMProvider = LLMProvider.OPENAI
    anthropic_api_key: SecretStr | None = None
    figma_token: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    openai_base_url: str | None = "https://openrouter.ai/api/v1"
    groq_api_key: SecretStr | None = None
    default_model: str = "openrouter/google/gemini-2.5-flash:free"
    fast_model: str = "openrouter/deepseek/deepseek-chat:free"
    # "smart" tier for code/design. litellm routes "anthropic/..." to the
    # Anthropic API using ANTHROPIC_API_KEY. If that key is missing the LLM
    # client transparently falls back to fast_model (see llm_client.py).
    smart_model: str = "anthropic/claude-3-5-sonnet-20241022"

    max_agents_per_turn: int = 2
    max_consecutive_agent_turns: int = 5
    min_response_delay_s: float = 1.5
    max_response_delay_s: float = 8.0
    autonomous_trigger_interval_s: int = 300
    debate_max_rounds: int = 4
    reaction_probability: float = 0.65

    working_memory_ttl_s: int = 3600
    working_memory_max_messages: int = 50
    semantic_retrieval_top_k: int = 8
    memory_importance_threshold: float = 0.55

    otel_endpoint: str | None = None
    prometheus_port: int = 9090

    @field_validator("default_model", "fast_model", mode="after")
    @classmethod
    def _ensure_openrouter_prefix(cls, v: str) -> str:
        """litellm routes to OpenRouter only when the model is prefixed
        ``openrouter/<provider>/<model>``. Add it if a bare slug was given."""
        known = ("openrouter/", "openai/", "anthropic/", "groq/", "gemini/")
        if v and "/" in v and not v.startswith(known):
            return f"openrouter/{v}"
        return v


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
