"""Read-after-write confirmation for the write tools.

TheBrain answers 200 when it accepts a write, and its reads by id come from
the authoritative store, so a write is *confirmed* once a read by id shows
it. Searches, name lookups and the graph are projections that lag writes and
are never used here.

A write tool reports, alongside its unchanged ``success``:

* ``"status": "confirmed"``: a read by id shows the change.
* ``"status": "accepted_pending"``: TheBrain accepted the write, but a read
  by id did not show it within the polling budget (about 3 s), or every
  read-back failed. The change may still land; it is not reported as failed.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from pydantic import BaseModel

from thebrain_mcp.api.client import (
    TheBrainAPI,
    TheBrainAPIError,
    TheBrainNotFoundError,
    TheBrainPartialWriteError,
)

logger = logging.getLogger(__name__)

CONFIRMED = "confirmed"
ACCEPTED_PENDING = "accepted_pending"

# Waits between read-backs, in seconds: about 3 s in all.
POLL_DELAYS = (0.2, 0.4, 0.8, 1.6)

# Colours may come back in another letter case than they were sent in.
_CASE_INSENSITIVE_FIELDS = frozenset({"foregroundColor", "backgroundColor", "color"})

T = TypeVar("T")


async def poll(
    api: TheBrainAPI, read: Callable[[], Awaitable[T]], done: Callable[[T], bool]
) -> tuple[T | None, bool]:
    """Read until ``done(value)`` holds or the polling budget runs out.

    A failed read counts as "not yet": it neither confirms nor refutes.

    Returns:
        The last value read (None if no read succeeded) and whether ``done``
        held for it.
    """
    value: T | None = None
    for delay in (0.0, *POLL_DELAYS):
        if delay:
            await api.retry_policy.sleep(delay)
        try:
            value = await read()
        except TheBrainAPIError as e:
            logger.info("Read-back failed, will poll again: %s", e)
            continue
        if done(value):
            return value, True
    return value, False


async def confirm_write(
    api: TheBrainAPI, read: Callable[[], Awaitable[T]], done: Callable[[T], bool]
) -> str:
    """The write ``status`` for a change that ``done`` recognises in ``read()``."""
    _, ok = await poll(api, read, done)
    return CONFIRMED if ok else ACCEPTED_PENDING


async def confirm_gone(api: TheBrainAPI, read: Callable[[], Awaitable[Any]]) -> str:
    """The write ``status`` for a delete: confirmed once ``read()`` answers 404."""

    async def missing() -> bool:
        try:
            await read()
        except TheBrainNotFoundError:
            return True
        return False

    return await confirm_write(api, missing, bool)


def partial_failure(key: str, error: TheBrainPartialWriteError) -> dict[str, Any]:
    """The tool result for a create that landed but was not finished."""
    return {
        "success": False,
        "error": f"{error}. It exists: do not create it again; update it by id instead.",
        key: {"id": error.created_id},
        "pending": error.pending,
    }


def has_fields(record: BaseModel, expected: dict[str, Any]) -> bool:
    """Whether *record* carries every API field in *expected* (camelCase keys)."""
    actual = record.model_dump(by_alias=True)
    return all(_same(key, actual.get(key), value) for key, value in expected.items())


def _same(key: str, actual: Any, expected: Any) -> bool:
    if key in _CASE_INSENSITIVE_FIELDS and isinstance(actual, str) and isinstance(expected, str):
        return actual.casefold() == expected.casefold()
    return actual == expected
