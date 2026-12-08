"""What the scripts in this directory share: finding the API key, and outwaiting rate limits.

Not a script itself; ``probe_consistency.py`` and ``reindex_brain.py`` import it.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Awaitable, Callable, Mapping
from typing import TypeVar

from thebrain_mcp.api.errors import TheBrainRateLimitedError

T = TypeVar("T")

API_KEY_ENV = "THEBRAIN_API_KEY"
# The macOS Keychain item that holds the key when it isn't in the environment. Create it with
#   security add-generic-password -s thebrain-api -a "$USER" -w
# (the final ``-w`` with no value prompts for the key, so it never lands in shell history).
KEYCHAIN_SERVICE = "thebrain-api"

# TheBrain answers 429 for a burst of requests. The client already retries briefly; a script
# that must finish (clean up, restore a name) waits much longer than a server tool would.
RATE_LIMIT_PAUSES = 5
RATE_LIMIT_PAUSE_SECONDS = 5.0


def keychain_password() -> str | None:
    """The key stored under ``KEYCHAIN_SERVICE``; None off macOS or when there is no such item."""
    try:
        done = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() or None if done.returncode == 0 else None


def resolve_api_key(
    env: Mapping[str, str] | None = None,
    keychain: Callable[[], str | None] = keychain_password,
) -> str | None:
    """``THEBRAIN_API_KEY`` if set, else the Keychain item. Callers must never print it."""
    key = (os.environ if env is None else env).get(API_KEY_ENV)
    return key or keychain()


NO_KEY_MESSAGE = (
    f"no TheBrain API key: set {API_KEY_ENV}, or store it in the macOS Keychain "
    f"(service '{KEYCHAIN_SERVICE}')"
)


async def outwait_rate_limit(
    call: Callable[[], Awaitable[T]], sleep: Callable[[float], Awaitable[None]]
) -> T:
    """``call()``, pausing and asking again while TheBrain answers 429; the last 429 is raised."""
    for attempt in range(RATE_LIMIT_PAUSES):
        try:
            return await call()
        except TheBrainRateLimitedError:
            if attempt == RATE_LIMIT_PAUSES - 1:
                raise
            await sleep(RATE_LIMIT_PAUSE_SECONDS)
    raise AssertionError("unreachable")  # pragma: no cover
