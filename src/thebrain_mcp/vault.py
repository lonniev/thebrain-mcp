"""In-memory session management for TheBrain MCP server.

Handles per-user sessions with TTL expiry. Credential persistence is
delegated to NeonCredentialVault (via Secure Courier), not stored here.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from tollbooth.session_cache import SessionCache

from thebrain_mcp.api.client import TheBrainAPI  # noqa: F401 — re-exported
from thebrain_mcp.config import get_settings

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class VaultError(Exception):
    """Base exception for vault operations."""


class VaultNotConfiguredError(VaultError):
    """Raised when the vault backend is not configured by the operator."""


class CredentialNotFoundError(VaultError):
    """Raised when no credentials are stored for a user."""


class DecryptionError(VaultError):
    """Raised when credential decryption fails."""


class CredentialValidationError(VaultError):
    """Raised when provided credentials fail validation against TheBrain API."""


# ---------------------------------------------------------------------------
# In-memory session store
# ---------------------------------------------------------------------------

SESSION_TTL_SECONDS = 3600  # 1 hour, matching JWT TTL


@dataclass
class UserSession:
    """Per-user session holding decrypted credentials."""

    api_key: str
    brain_id: str
    api_client: TheBrainAPI
    created_at: float = field(default_factory=time.time)
    active_brain_id: str | None = None

    def __repr__(self) -> str:
        age = int(time.time() - self.created_at)
        return (
            f"UserSession(brain_id={self.brain_id!r}, "
            f"active_brain_id={self.active_brain_id!r}, "
            f"age={age}s, api_key=<redacted>)"
        )

    @property
    def is_expired(self) -> bool:
        return (time.time() - self.created_at) > SESSION_TTL_SECONDS

    @property
    def age_seconds(self) -> int:
        return int(time.time() - self.created_at)


_sessions: SessionCache[UserSession] = SessionCache(ttl_seconds=SESSION_TTL_SECONDS)

# The client each user's session was built with, kept until it is closed.
# SessionCache drops expired sessions silently, so this is how their
# connection pools get closed instead of leaking for the life of the process.
_clients: dict[str, TheBrainAPI] = {}

# A replaced or expired session's client may still be serving a call that
# fetched it moments earlier, so it is closed only after this long.
CLIENT_CLOSE_GRACE_SECONDS = 120.0

_closing: set[asyncio.Task[None]] = set()


def _retire_client(user_id: str) -> None:
    """Close the client *user_id*'s session owned, after the grace period."""
    client = _clients.pop(user_id, None)
    if client is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(client.close())
        return

    def close() -> None:
        task = loop.create_task(client.close())
        _closing.add(task)
        task.add_done_callback(_closing.discard)

    loop.call_later(CLIENT_CLOSE_GRACE_SECONDS, close)


def _retire_expired_clients() -> None:
    for user_id in [u for u in _clients if u not in _sessions]:
        _retire_client(user_id)


def get_session(user_id: str) -> UserSession | None:
    """Get active session, returning None if expired or absent."""
    session = _sessions.get(user_id)
    if session is None:
        _retire_client(user_id)
    return session


def set_session(user_id: str, api_key: str, brain_id: str) -> UserSession:
    """Create or replace a session with a new TheBrainAPI client.

    The replaced client, and those of any other expired sessions, are closed.
    """
    _retire_client(user_id)
    client = TheBrainAPI(api_key, api_version=get_settings().thebrain_api_version)
    session = UserSession(
        api_key=api_key,
        brain_id=brain_id,
        api_client=client,
        active_brain_id=brain_id,
    )
    _sessions.set(user_id, session)
    _clients[user_id] = client
    _retire_expired_clients()
    return session


def clear_session(user_id: str) -> None:
    """Remove a session and close its client."""
    _sessions.clear(user_id)
    _retire_client(user_id)
