"""Errors raised by the TheBrain API client.

Importable from ``thebrain_mcp.api.client`` as before; they live here so the
retry policy can branch on them without importing the client.
"""

from typing import Any


class TheBrainAPIError(Exception):
    """TheBrain API error.

    Subclasses say what kind of failure it was so callers can branch on type;
    every subclass keeps the message the flat error always carried.
    """


class TheBrainHTTPError(TheBrainAPIError):
    """TheBrain answered with an HTTP error status."""

    def __init__(
        self, message: str, *, status: int, method: str, endpoint: str, body: str = ""
    ) -> None:
        super().__init__(message)
        self.status = status
        self.method = method
        self.endpoint = endpoint
        self.body = body


class TheBrainNotFoundError(TheBrainHTTPError):
    """HTTP 404: the thought, link, note or attachment is not there."""


class TheBrainRateLimitedError(TheBrainHTTPError):
    """HTTP 429, with the server's Retry-After in seconds when it sent one."""

    def __init__(self, message: str, *, retry_after: float | None, **kwargs: Any) -> None:
        super().__init__(message, **kwargs)
        self.retry_after = retry_after


class TheBrainUpstreamError(TheBrainHTTPError):
    """HTTP 5xx: a fault inside TheBrain's hosted API."""


class TheBrainTransportError(TheBrainAPIError):
    """The exchange failed below HTTP: connect, timeout, or a dropped connection.

    ``maybe_sent`` is False only when the failure happened before the request
    could have left this process (no connection, or no free pool slot), so the
    server cannot have acted on it. Otherwise it may have been applied.
    """

    def __init__(self, message: str, *, maybe_sent: bool) -> None:
        super().__init__(message)
        self.maybe_sent = maybe_sent


class TheBrainPartialWriteError(TheBrainAPIError):
    """A thought or link was created, but a follow-up change to it failed.

    ``created_id`` is the id of what now exists, so callers can report it
    instead of losing it (and so nobody creates it a second time); ``pending``
    names the API fields that were not set.
    """

    def __init__(self, message: str, *, created_id: str, pending: list[str]) -> None:
        super().__init__(message)
        self.created_id = created_id
        self.pending = pending
