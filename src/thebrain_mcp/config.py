"""Configuration management for TheBrain MCP server.

With nsec-only bootstrap, Settings contains only the operator's Nostr
identity and tuning parameters.  All secrets (BTCPay, TheBrain API key)
are delivered via Secure Courier credential templates.
"""

from __future__ import annotations

from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """TheBrain MCP server settings.

    Only one env var is required to boot: TOLLBOOTH_NOSTR_OPERATOR_NSEC.
    Everything else has sensible defaults or is delivered via Secure Courier.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── Nostr identity (one env var to boot) ─────────────────────────
    tollbooth_nostr_operator_nsec: str | None = None
    tollbooth_nostr_relays: str | None = None

    # ── TheBrain API (tuning with default) ───────────────────────────
    thebrain_api_url: str = "https://api.bra.in"
    # "v1" falls back to the unversioned API should v2 misbehave.
    thebrain_api_version: Literal["v1", "v2"] = "v2"

    # ── Credit economics (tuning with defaults) ──────────────────────
    credit_ttl_seconds: int | None = 604800  # 7 days
    dpyc_registry_cache_ttl_seconds: int = 300

    # ── Domain tuning ────────────────────────────────────────────────
    attachment_safe_directory: str = "/tmp/thebrain-attachments"

    # ── Constraint Engine (opt-in) ───────────────────────────────────
    constraints_enabled: bool = False
    constraints_config: str | None = None


def get_settings() -> Settings:
    """Get application settings."""
    return Settings()
