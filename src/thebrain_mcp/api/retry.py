"""Bounded retries for TheBrain API calls that are safe to send again.

TheBrain's hosted API sheds load with empty-body 5xx answers and 429s, and a
single blip used to fail the whole tool call. Calls are retried with capped,
fully-jittered exponential backoff, but only when sending the request again
cannot do anything the first send did not:

* ``Replay.ALWAYS``: reads, JSON Patch (sets fields to values), DELETE, and
  POST /links (TheBrain upserts a link by its thought pair).
* ``Replay.IF_UNSENT``: creates and appends. Retried only when TheBrain cannot
  have acted on the request: a 429, or a fault before the request left this
  process. A 5xx or a timeout may hide a write that landed, and blindly
  sending it again would create a second thought or append the text twice.
* ``Replay.NEVER``: multipart uploads, whose file stream is spent by the
  first send.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum

from thebrain_mcp.api.errors import (
    TheBrainAPIError,
    TheBrainRateLimitedError,
    TheBrainTransportError,
    TheBrainUpstreamError,
)

# 5xx answers that mean "busy or briefly broken", not "this request is wrong".
RETRYABLE_STATUSES = frozenset({500, 502, 503, 504})


class Replay(Enum):
    """How safe a request is to send again."""

    ALWAYS = "always"
    IF_UNSENT = "if_unsent"
    NEVER = "never"


def replay_for(method: str, endpoint: str, *, multipart: bool = False) -> Replay:
    """Classify a TheBrain API request by whether it may be sent twice."""
    if multipart:
        return Replay.NEVER
    if method != "POST" or endpoint.startswith("/links/"):
        return Replay.ALWAYS
    return Replay.IF_UNSENT


def may_have_applied(error: TheBrainAPIError) -> bool:
    """Whether TheBrain may have acted on a request that failed with *error*."""
    if isinstance(error, TheBrainTransportError):
        return error.maybe_sent
    return isinstance(error, TheBrainUpstreamError)


@dataclass(frozen=True)
class RetryPolicy:
    """Bounds on retrying one TheBrain API call.

    Attributes:
        max_attempts: Sends per call, the first one included.
        base_delay: Backoff ceiling, in seconds, before the second send; it
            doubles per attempt up to ``max_delay``. The wait is drawn
            uniformly below the ceiling ("full jitter").
        max_delay: Largest backoff ceiling, in seconds.
        max_retry_after: Longest 429 ``Retry-After`` honoured, in seconds. A
            longer one fails the call at once instead of stalling the tool.
        budget: Most total seconds one call may spend waiting between sends.
        sleep: Awaitable sleep; tests substitute a clock.
        jitter: Returns a float in [0, 1); tests substitute a fixed value.
    """

    max_attempts: int = 3
    base_delay: float = 0.25
    max_delay: float = 2.0
    max_retry_after: float = 10.0
    budget: float = 15.0
    sleep: Callable[[float], Awaitable[None]] = field(default=asyncio.sleep, compare=False)
    jitter: Callable[[], float] = field(default=random.random, compare=False)

    def delay_before_retry(
        self, error: TheBrainAPIError, *, attempt: int, replay: Replay, waited: float
    ) -> float | None:
        """Seconds to wait before sending again after *error*, or None to give up.

        Args:
            error: Why send number *attempt* failed.
            attempt: How many sends this call has made so far.
            replay: How safe the request is to send again.
            waited: Seconds this call has already spent waiting.
        """
        if attempt >= self.max_attempts or not self._retryable(error, replay):
            return None
        if isinstance(error, TheBrainRateLimitedError) and error.retry_after is not None:
            if error.retry_after > self.max_retry_after:
                return None
            delay = error.retry_after
        else:
            ceiling = min(self.max_delay, self.base_delay * 2 ** (attempt - 1))
            delay = self.jitter() * ceiling
        return delay if waited + delay <= self.budget else None

    @staticmethod
    def _retryable(error: TheBrainAPIError, replay: Replay) -> bool:
        if replay is Replay.NEVER:
            return False
        if isinstance(error, TheBrainRateLimitedError):
            return True
        if isinstance(error, TheBrainTransportError):
            return replay is Replay.ALWAYS or not error.maybe_sent
        if isinstance(error, TheBrainUpstreamError):
            return replay is Replay.ALWAYS and error.status in RETRYABLE_STATUSES
        return False
