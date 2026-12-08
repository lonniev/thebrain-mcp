"""Read-your-writes for one patron session's recent thought writes.

TheBrain's search and nameExact index lags writes by up to
``INDEX_LAG_SECONDS``, so a thought created a moment ago is not found by
name, one renamed is still found under its old name, and one deleted is still
found. Each TheBrainAPI client (one per patron session) remembers the
thoughts it created, renamed or deleted for ``OVERLAY_TTL_SECONDS``, and the
name lookups and search merge that in. Anything the overlay adds is read back
by id first, so it is only ever reported if it really exists under that name.
"""

from __future__ import annotations

import html
import time
from dataclasses import dataclass

from tollbooth.session_cache import SessionCache

# TheBrain documents its search index as lagging writes by up to 15 s.
INDEX_LAG_SECONDS = 15
OVERLAY_TTL_SECONDS = 60
OVERLAY_MAX_ENTRIES = 500


@dataclass(frozen=True)
class RecentThought:
    """What this session last did to a thought: its name now, or that it is gone."""

    thought_id: str
    name: str | None
    deleted: bool
    at: float


def same_name(stored: str | None, name: str | None) -> bool:
    """Whether a stored name is *name*; a create may have HTML-escaped it (#207)."""
    return stored is not None and name is not None and html.unescape(stored) == name


class RecentWrites:
    """Thoughts this session wrote in the last ``ttl_seconds``, per brain."""

    def __init__(
        self, ttl_seconds: int = OVERLAY_TTL_SECONDS, max_entries: int = OVERLAY_MAX_ENTRIES
    ) -> None:
        self._cache: SessionCache[RecentThought] = SessionCache(
            ttl_seconds=ttl_seconds, max_size=max_entries
        )
        # SessionCache cannot be listed, so the keys are kept in write order too.
        self._keys: dict[str, None] = {}

    @staticmethod
    def _key(brain_id: str, thought_id: str) -> str:
        return f"{brain_id}/{thought_id}"

    def _put(self, brain_id: str, entry: RecentThought) -> None:
        key = self._key(brain_id, entry.thought_id)
        self._cache.set(key, entry)
        self._keys.pop(key, None)
        self._keys[key] = None

    def named(self, brain_id: str, thought_id: str, name: str) -> None:
        """This session created *thought_id*, or renamed it, as *name*."""
        self._put(brain_id, RecentThought(thought_id, name, deleted=False, at=time.time()))

    def deleted(self, brain_id: str, thought_id: str) -> None:
        """This session deleted *thought_id*."""
        self._put(brain_id, RecentThought(thought_id, None, deleted=True, at=time.time()))

    def get(self, brain_id: str, thought_id: str) -> RecentThought | None:
        return self._cache.get(self._key(brain_id, thought_id))

    def forget(self, brain_id: str, thought_id: str) -> None:
        key = self._key(brain_id, thought_id)
        self._cache.clear(key)
        self._keys.pop(key, None)

    def entries(self, brain_id: str) -> list[RecentThought]:
        """This brain's unexpired entries, newest first."""
        prefix = f"{brain_id}/"
        found: list[RecentThought] = []
        for key in reversed(list(self._keys)):
            entry = self._cache.get(key)
            if entry is None:
                del self._keys[key]
            elif key.startswith(prefix):
                found.append(entry)
        return found

    def live(self, brain_id: str) -> list[RecentThought]:
        """This brain's unexpired, undeleted entries, newest first."""
        return [e for e in self.entries(brain_id) if not e.deleted]

    def wrote_within(self, brain_id: str, seconds: float) -> bool:
        """Whether this session wrote a thought in this brain in the last *seconds*."""
        return any(time.time() - e.at <= seconds for e in self.entries(brain_id))

    def stale_under(self, brain_id: str, thought_id: str, name: str) -> bool:
        """Whether the index finding *thought_id* under *name* is stale: it was
        since deleted or renamed."""
        entry = self.get(brain_id, thought_id)
        return entry is not None and (entry.deleted or not same_name(name, entry.name))
