"""Validated nonsecret application configuration."""

from pathlib import Path

from pydantic import Field, HttpUrl, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from mailbrief.domain.analysis import MAX_ANALYSIS_BATCH
from mailbrief.domain.messages import ProviderKind
from mailbrief.domain.preferences import (
    AI_BODY_CHARS_MAX,
    AI_OUTPUT_TOKENS_MAX,
    AI_OUTPUT_TOKENS_MIN,
    AI_REQUESTS_MAX,
    AI_TIMEOUT_MAX,
    AI_TIMEOUT_MIN,
)
from mailbrief.errors import ConfigurationError

BUNDLED_GOOGLE_CLIENT = Path(__file__).parent / "resources" / "google-oauth.json"


class Settings(BaseSettings):
    """Configuration loaded from ``MAILBRIEF_`` environment variables."""

    model_config = SettingsConfigDict(env_prefix="MAILBRIEF_", extra="ignore")

    email_provider: ProviderKind = ProviderKind.GMAIL
    gmail_oauth_client_path: Path | None = None
    microsoft_client_id: str | None = None
    graph_base_url: HttpUrl = HttpUrl("https://graph.microsoft.com/v1.0")
    groq_model: str | None = None
    experimental_local_ai: bool = False
    reply_evidence: bool = False
    ai_batch_size: int = Field(default=1, ge=1, le=MAX_ANALYSIS_BATCH)
    ai_early_reuse: bool = True
    ai_body_character_limit: int = Field(default=4_000, ge=1, le=AI_BODY_CHARS_MAX)
    ai_max_output_tokens: int = Field(
        default=4_000, ge=AI_OUTPUT_TOKENS_MIN, le=AI_OUTPUT_TOKENS_MAX
    )
    # Twice the largest brief, so a full brief can absorb one retry per message.
    ai_max_requests_per_run: int = Field(default=20, ge=1, le=AI_REQUESTS_MAX)
    ai_timeout_seconds: float = Field(default=120, ge=AI_TIMEOUT_MIN, le=AI_TIMEOUT_MAX)

    @field_validator("graph_base_url")
    @classmethod
    def validate_graph_base_url(cls, value: HttpUrl) -> HttpUrl:
        """Prevent configuration from redirecting Microsoft bearer tokens."""
        if (
            value.scheme != "https"
            or value.host != "graph.microsoft.com"
            or value.username is not None
            or value.password is not None
            or value.query is not None
            or value.fragment is not None
            or value.port not in {None, 443}
            or (value.path or "").rstrip("/") != "/v1.0"
        ):
            raise ValueError("Microsoft Graph URL must be the public v1.0 HTTPS endpoint")
        return value

    def require_microsoft_client_id(self) -> str:
        """Return configured Microsoft client ID or an actionable error."""
        value = (self.microsoft_client_id or "").strip()
        if not value:
            raise ConfigurationError(
                "Microsoft integration is not configured; set MAILBRIEF_MICROSOFT_CLIENT_ID."
            )
        return value

    def require_local_ai(self) -> None:
        """Keep experimental local setup/inference off unless explicitly enabled."""
        if not self.experimental_local_ai:
            raise ConfigurationError(
                "Local AI is experimental and disabled. "
                "Set MAILBRIEF_EXPERIMENTAL_LOCAL_AI=true to enable it. "
                "No cloud fallback was selected."
            )

    def require_groq_model(self) -> str:
        """Return the configured Groq model or an actionable error."""
        value = (self.groq_model or "").strip()
        if not value:
            raise ConfigurationError(
                "Set MAILBRIEF_GROQ_MODEL to a Groq model that supports Structured Outputs."
            )
        return value

    def require_gmail_oauth_client_path(self) -> Path:
        """Return the configured Google desktop OAuth client file."""
        if self.gmail_oauth_client_path is None:
            if BUNDLED_GOOGLE_CLIENT.is_file():
                return BUNDLED_GOOGLE_CLIENT
            raise ConfigurationError(
                "This build has no Google sign-in configuration. Use a configured Forewit build. "
                "Set MAILBRIEF_GMAIL_OAUTH_CLIENT_PATH to use a custom Desktop OAuth client file."
            )
        return self.gmail_oauth_client_path.expanduser()
