"""TheBrain API client using httpx."""

import html
import http.cookiejar
import json
import logging
import mimetypes
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal

import httpx

from thebrain_mcp.api.errors import (
    TheBrainAPIError,
    TheBrainHTTPError,
    TheBrainNotFoundError,
    TheBrainPartialWriteError,
    TheBrainRateLimitedError,
    TheBrainTransportError,
    TheBrainUpstreamError,
)
from thebrain_mcp.api.models import (
    Attachment,
    Brain,
    BrainStats,
    Link,
    Modification,
    Note,
    SearchResult,
    Thought,
    ThoughtGraph,
)
from thebrain_mcp.api.recent import RecentWrites
from thebrain_mcp.api.retry import Replay, RetryPolicy, may_have_applied, replay_for
from thebrain_mcp.utils.constants import MIME_TYPES, AccessType, SearchResultType

logger = logging.getLogger(__name__)

ApiVersion = Literal["v1", "v2"]
DEFAULT_API_VERSION: ApiVersion = "v2"
# v1 lives at the unversioned paths; v2 under /v2/.
_PATH_PREFIX: dict[str, str] = {"v1": "", "v2": "/v2"}

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

# Characters TheBrain's POST /thoughts path HTML-entity-encodes in name/label.
# PATCH does not encode them — see issue #207 and docs/upstream-limitations.md.
_HTML_ENTITY_CHARS = frozenset("&<>\"'")


async def finish_create(
    write: Awaitable[Any], what: str, created_id: str, fields: dict[str, Any]
) -> None:
    """Await the PATCH that finishes a create; if it fails, keep the new id (D1).

    Raises:
        TheBrainPartialWriteError: the PATCH failed; *created_id* exists.
    """
    try:
        await write
    except TheBrainAPIError as e:
        raise TheBrainPartialWriteError(
            f"{what} {created_id} was created, but setting its {', '.join(fields)} failed: {e}",
            created_id=created_id,
            pending=list(fields),
        ) from e


def _validate_uuid(value: str, param_name: str) -> str:
    """Validate that value is a well-formed UUID. Returns the value unchanged."""
    if not _UUID_RE.match(value):
        raise ValueError(
            f"Invalid {param_name}: '{value}' is not a valid UUID. "
            f"TheBrain requires full UUIDs (e.g., '9e115e02-fedb-4254-a1ae-39cce16c63e6')."
        )
    return value


def _field_needs_entity_repair(value: str) -> bool:
    """True if value contains characters TheBrain's create path HTML-escapes."""
    return any(ch in value for ch in _HTML_ENTITY_CHARS)


# httpx failures raised before any request byte is written.
_UNSENT_FAULTS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def _retry_after_seconds(value: str | None) -> float | None:
    """Parse a Retry-After header (delta-seconds or HTTP-date) into seconds."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def _http_error(method: str, endpoint: str, exc: httpx.HTTPStatusError) -> TheBrainHTTPError:
    """Type an upstream HTTP error, keeping the :func:`_format_http_error` message."""
    status = exc.response.status_code
    message = _format_http_error(method, endpoint, exc)
    where = {"status": status, "method": method, "endpoint": endpoint,
             "body": exc.response.text}
    if status == 404:
        return TheBrainNotFoundError(message, **where)
    if status == 429:
        retry_after = _retry_after_seconds(exc.response.headers.get("retry-after"))
        return TheBrainRateLimitedError(message, retry_after=retry_after, **where)
    if status >= 500:
        return TheBrainUpstreamError(message, **where)
    return TheBrainHTTPError(message, **where)


def _already_attached(error: TheBrainHTTPError) -> str | None:
    """The attachment id in v2's 409 UrlAlreadyAttached answer, if that is what *error* is.

    The answer's shape is not documented beyond "error 'UrlAlreadyAttached'
    with the attachmentId", so both ``attachmentId`` and ``id`` are accepted.
    """
    if error.status != 409:
        return None
    try:
        answer = json.loads(error.body)
    except ValueError:
        return None
    if not isinstance(answer, dict) or answer.get("error") != "UrlAlreadyAttached":
        return None
    return answer.get("attachmentId") or answer.get("id")


class _RejectAllCookies(http.cookiejar.DefaultCookiePolicy):
    """Keep no cookies. api.bra.in sets Azure's ARRAffinity cookie, and replaying
    it pins every call in a session to one App Service instance, so a bad
    instance keeps failing that patron until the session expires."""

    def set_ok(self, cookie: http.cookiejar.Cookie, request: Any) -> bool:
        return False


def _format_http_error(method: str, endpoint: str, exc: httpx.HTTPStatusError) -> str:
    """Build a self-describing message for an upstream TheBrain HTTP error.

    A bare upstream 5xx with an empty body (which TheBrain returns when its
    own search/name-resolution subsystem faults) is otherwise surfaced as a
    contentless 'HTTP 500: ' — which reads like a fault in this server and has
    misled responders into hunting for a local full-text index that does not
    exist (search is proxied to TheBrain, not indexed here). Name the source
    and the situation so the next failure explains itself.
    """
    status = exc.response.status_code
    body = exc.response.text.strip()
    if status >= 500 and not body:
        return (
            f"TheBrain API returned HTTP {status} with an empty body for "
            f"{method} {endpoint}. This is an upstream fault in TheBrain's hosted "
            f"API (api.bra.in), not in this MCP server — UUID-addressed reads and "
            f"all writes are unaffected. The search and name-resolution endpoints "
            f"(/search, ?nameExact) are proxied to TheBrain and have no local index "
            f"to rebuild. Retry later; if it persists, TheBrain's service is degraded."
        )
    return f"HTTP {status}: {body}" if body else f"HTTP {status}: (empty body) for {method} {endpoint}"


class TheBrainAPI:
    """TheBrain API client."""

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.bra.in",
        transport: httpx.AsyncBaseTransport | None = None,
        retry_policy: RetryPolicy | None = None,
        api_version: ApiVersion = DEFAULT_API_VERSION,
    ) -> None:
        """Initialize TheBrain API client.

        Args:
            api_key: TheBrain API key
            base_url: Base URL for TheBrain API
            transport: Optional httpx transport; tests pass the fake TheBrain's
                MockTransport here. Production uses httpx's default.
            retry_policy: Bounds on resending failed calls; see
                :mod:`thebrain_mcp.api.retry`.
            api_version: "v2" (paths under /v2/) or "v1" (the unversioned
                paths). Endpoints below are written without the prefix; it is
                added when a request is sent, so messages read the same.
        """
        self.api_key = api_key
        self.base_url = base_url
        self.api_version = api_version
        if api_version not in _PATH_PREFIX:
            raise ValueError(f"Unknown TheBrain API version {api_version!r}; use 'v1' or 'v2'.")
        self._prefix = _PATH_PREFIX[api_version]
        self.retry_policy = retry_policy or RetryPolicy()
        # This session's recent creates, renames and deletes, merged into
        # name lookups and search while the index catches up.
        self.recent = RecentWrites()
        self.client = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=30.0,
            transport=transport,
            cookies=http.cookiejar.CookieJar(policy=_RejectAllCookies()),
        )

    def path(self, endpoint: str) -> str:
        """The URL path that reaches *endpoint* in this client's API version."""
        return f"{self._prefix}{endpoint}"

    async def close(self) -> None:
        """Close the HTTP client."""
        await self.client.aclose()

    async def __aenter__(self) -> "TheBrainAPI":
        """Async context manager entry."""
        return self

    async def __aexit__(self, *args: Any) -> None:
        """Async context manager exit."""
        await self.close()

    async def _send(
        self,
        method: str,
        endpoint: str,
        parse: Callable[[httpx.Response], Any],
        *,
        label: str | None = None,
        replay: Replay = Replay.ALWAYS,
        **request: Any,
    ) -> Any:
        """Send a request, resending it as ``self.retry_policy`` and *replay* allow.

        A DELETE that answers 404 after an earlier send may have landed is the
        thing being already gone, so it returns
        ``{"success": True, "already_absent": True}``.

        Args:
            method: HTTP method
            endpoint: API endpoint
            parse: Turns a successful response into the return value
            label: Endpoint name used in error messages (defaults to endpoint)
            replay: How safe the request is to send again
            **request: Passed to ``httpx.AsyncClient.request``

        Raises:
            TheBrainHTTPError: TheBrain answered with an error status
            TheBrainTransportError: the exchange failed below HTTP
            TheBrainAPIError: anything else, such as an unparseable answer
        """
        policy = self.retry_policy
        attempt, waited, earlier_send_may_have_landed = 0, 0.0, False
        while True:
            attempt += 1
            try:
                return await self._send_once(method, endpoint, parse, label, request)
            except TheBrainNotFoundError:
                if method == "DELETE" and earlier_send_may_have_landed:
                    return {"success": True, "already_absent": True}
                raise
            except TheBrainAPIError as e:
                delay = policy.delay_before_retry(
                    e, attempt=attempt, replay=replay, waited=waited
                )
                if delay is None:
                    raise
                earlier_send_may_have_landed |= may_have_applied(e)
                logger.warning(
                    "TheBrain %s %s failed (%s); retry %d in %.2fs",
                    method, label or endpoint, e, attempt, delay,
                )
                await policy.sleep(delay)
                waited += delay

    async def _send_once(
        self,
        method: str,
        endpoint: str,
        parse: Callable[[httpx.Response], Any],
        label: str | None,
        request: dict[str, Any],
    ) -> Any:
        """Send one request and parse its answer, raising typed TheBrainAPIErrors."""
        try:
            response = await self.client.request(method=method, url=self.path(endpoint), **request)
            response.raise_for_status()
            return parse(response)
        except httpx.HTTPStatusError as e:
            raise _http_error(method, label or endpoint, e) from e
        except httpx.TransportError as e:
            raise TheBrainTransportError(
                f"Request failed: {e}", maybe_sent=not isinstance(e, _UNSENT_FAULTS)
            ) from e
        except Exception as e:
            raise TheBrainAPIError(f"Request failed: {e}") from e

    async def _request(
        self,
        method: str,
        endpoint: str,
        json_data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """Make HTTP request to TheBrain API.

        Args:
            method: HTTP method
            endpoint: API endpoint
            json_data: JSON request body
            files: Files for multipart upload
            params: Query parameters

        Returns:
            Response data (JSON, text, or bytes)

        Raises:
            TheBrainAPIError: If request fails
        """

        def parse(response: httpx.Response) -> Any:
            content_type = response.headers.get("content-type", "")
            if "application/json" in content_type:
                return response.json()
            elif method == "DELETE" or response.status_code == 204:
                return {"success": True}
            elif "file-content" in endpoint:
                return response.content
            else:
                return response.text

        return await self._send(
            method,
            endpoint,
            parse,
            replay=replay_for(method, endpoint, multipart=files is not None),
            json=json_data,
            files=files,
            params=params,
        )

    async def _patch(self, endpoint: str, operations: list[dict[str, Any]]) -> Any:
        """Send a JSON Patch request (bare array, application/json-patch+json)."""

        def parse(response: httpx.Response) -> Any:
            if "application/json" in response.headers.get("content-type", ""):
                return response.json()
            return response.text

        return await self._send(
            "PATCH",
            endpoint,
            parse,
            content=json.dumps(operations),
            headers={"Content-Type": "application/json-patch+json"},
        )

    # Brain Management

    async def list_brains(self) -> list[Brain]:
        """List all brains."""
        data = await self._request("GET", "/brains")
        return [Brain.model_validate(brain) for brain in data]

    async def get_brain(self, brain_id: str) -> Brain:
        """Get brain details."""
        _validate_uuid(brain_id, "brain_id")
        data = await self._request("GET", f"/brains/{brain_id}")
        return Brain.model_validate(data)

    async def get_brain_stats(self, brain_id: str) -> BrainStats:
        """Get brain statistics."""
        _validate_uuid(brain_id, "brain_id")
        data = await self._request("GET", f"/brains/{brain_id}/statistics")
        return BrainStats.model_validate(data)

    async def get_brain_modifications(
        self,
        brain_id: str,
        max_logs: int = 100,
        start_time: str | None = None,
        end_time: str | None = None,
    ) -> list[Modification]:
        """Get brain modification history.

        TheBrain answers 400 when ``maxLogs`` is missing, so it is always sent.
        """
        _validate_uuid(brain_id, "brain_id")
        params: dict[str, Any] = {"maxLogs": max_logs}
        if start_time:
            params["startTime"] = start_time
        if end_time:
            params["endTime"] = end_time

        data = await self._request("GET", f"/brains/{brain_id}/modifications", params=params)
        return [Modification.model_validate(mod) for mod in data]

    # Thought Operations

    async def create_thought(self, brain_id: str, thought_data: dict[str, Any]) -> dict[str, Any]:
        """Create a new thought.

        Returns a dict with at least 'id' field. The API may return minimal data,
        so we return the raw response instead of validating as a full Thought.

        Upstream quirk (issue #207): POST /thoughts HTML-entity-encodes ``name``
        and ``label`` (``&`` becomes the HTML entity for ampersand, etc.) while
        PATCH does not. When the caller supplies those characters we immediately
        re-PATCH the verbatim values so the thought round-trips the same way
        ``update_thought`` does.

        A create that names no ``acType`` is private, as v1 makes it; v2 would
        make it public, so the default is sent explicitly.
        """
        _validate_uuid(brain_id, "brain_id")
        body = {"acType": int(AccessType.PRIVATE), **thought_data}
        data = await self._request("POST", f"/thoughts/{brain_id}", json_data=body)

        thought_id = data.get("id") if isinstance(data, dict) else None
        if thought_id:
            self.recent.named(brain_id, thought_id, thought_data["name"])
            repairs = await self.repair_entities(brain_id, thought_id, thought_data)
            # Prefer the caller-supplied (unescaped) fields in the return value
            # so create responses match what get_thought will now return.
            data = {**data, **repairs}

        return data

    async def repair_entities(
        self, brain_id: str, thought_id: str, thought_data: dict[str, Any]
    ) -> dict[str, Any]:
        """Re-PATCH the name and label a create HTML-escaped (issue #207).

        Returns:
            The fields re-PATCHed (empty when nothing needed it).

        Raises:
            TheBrainPartialWriteError: the PATCH failed; the thought exists.
        """
        repairs: dict[str, Any] = {
            key: value
            for key in ("name", "label")
            if isinstance(value := thought_data.get(key), str)
            and _field_needs_entity_repair(value)
        }
        if repairs:
            await finish_create(
                self.update_thought(brain_id, thought_id, repairs), "Thought", thought_id, repairs
            )
        return repairs

    async def get_thought(self, brain_id: str, thought_id: str) -> Thought:
        """Get thought details."""
        _validate_uuid(brain_id, "brain_id")
        _validate_uuid(thought_id, "thought_id")
        data = await self._request("GET", f"/thoughts/{brain_id}/{thought_id}")
        return Thought.model_validate(data)

    async def update_thought(
        self, brain_id: str, thought_id: str, updates: dict[str, Any]
    ) -> dict[str, Any]:
        """Update thought using JSON Patch (bare array format)."""
        _validate_uuid(brain_id, "brain_id")
        _validate_uuid(thought_id, "thought_id")
        patches = [
            {"op": "replace", "path": f"/{key}", "value": value}
            for key, value in updates.items()
        ]
        answer = await self._patch(f"/thoughts/{brain_id}/{thought_id}", patches)
        if isinstance(updates.get("name"), str):
            self.recent.named(brain_id, thought_id, updates["name"])
        return answer

    async def delete_thought(self, brain_id: str, thought_id: str) -> dict[str, bool]:
        """Delete a thought."""
        _validate_uuid(brain_id, "brain_id")
        _validate_uuid(thought_id, "thought_id")
        answer = await self._request("DELETE", f"/thoughts/{brain_id}/{thought_id}")
        self.recent.deleted(brain_id, thought_id)
        return answer

    async def get_thought_graph(
        self, brain_id: str, thought_id: str, include_siblings: bool = False
    ) -> ThoughtGraph:
        """Get thought with all connections."""
        _validate_uuid(brain_id, "brain_id")
        _validate_uuid(thought_id, "thought_id")
        params = {"includeSiblings": str(include_siblings).lower()}
        data = await self._request(
            "GET", f"/thoughts/{brain_id}/{thought_id}/graph", params=params
        )
        return ThoughtGraph.model_validate(data)

    async def search_thoughts(
        self,
        brain_id: str,
        query_text: str,
        max_results: int = 30,
        only_search_thought_names: bool = False,
    ) -> list[SearchResult]:
        """Search for thoughts."""
        _validate_uuid(brain_id, "brain_id")
        params = {
            "queryText": query_text,
            "maxResults": max_results,
            "onlySearchThoughtNames": str(only_search_thought_names).lower(),
        }
        data = await self._request("GET", f"/search/{brain_id}", params=params)
        results = [SearchResult.model_validate(result) for result in data]
        return await self._overlay_search(brain_id, query_text, results, max_results)

    async def _overlay_search(
        self, brain_id: str, query_text: str, results: list[SearchResult], max_results: int
    ) -> list[SearchResult]:
        """Merge this session's recent writes into search results (see api.recent).

        Deleted thoughts are dropped, renamed ones carry their new name, and
        thoughts created or renamed to a name containing the query come first.
        """
        kept: list[SearchResult] = []
        for result in results:
            thought = result.source_thought
            entry = self.recent.get(brain_id, thought.id) if thought else None
            if entry is not None and entry.deleted:
                continue
            if thought and entry is not None and entry.name is not None:
                renamed = thought.model_copy(update={"name": entry.name})
                result = result.model_copy(update={"source_thought": renamed, "name": entry.name})
            kept.append(result)
        shown = {r.source_thought.id for r in kept if r.source_thought}
        wanted = query_text.casefold()
        fresh = [
            SearchResult(
                name=thought.name,
                searchResultType=SearchResultType.THOUGHT,
                sourceThought=thought,
                from_session_overlay=True,
            )
            for thought in await self._recent_thoughts(
                brain_id,
                lambda name: wanted in name.casefold(),
                skip=shown,
            )
        ]
        return (fresh + kept)[:max_results]

    async def _recent_thoughts(
        self, brain_id: str, matches: Callable[[str], bool], *, skip: set[str]
    ) -> list[Thought]:
        """This session's recent thoughts whose name *matches*, read back by id."""
        found = []
        for entry in self.recent.live(brain_id):
            if entry.thought_id in skip or entry.name is None or not matches(entry.name):
                continue
            try:
                thought = await self.get_thought(brain_id, entry.thought_id)
            except TheBrainNotFoundError:
                self.recent.forget(brain_id, entry.thought_id)
                continue
            except TheBrainAPIError as e:
                logger.info("Recent thought %s unreadable: %s", entry.thought_id, e)
                continue
            if matches(html.unescape(thought.name)):
                found.append(thought)
        return found

    async def _thoughts_named(self, brain_id: str, name_exact: str) -> list[Thought]:
        """Every thought the nameExact lookup returns; [] when TheBrain answers 404."""
        _validate_uuid(brain_id, "brain_id")

        def parse(response: httpx.Response) -> list[Thought]:
            data = response.json()
            if isinstance(data, list):
                return [Thought.model_validate(t) for t in data]
            return [Thought.model_validate(data)]

        try:
            indexed = await self._send(
                "GET",
                f"/thoughts/{brain_id}",
                parse,
                label=f"/thoughts/{brain_id}?nameExact",
                params={"nameExact": name_exact},
            )
        except TheBrainNotFoundError:
            indexed = []
        # This session's own recent writes come first: the index lags them.
        indexed = [t for t in indexed if not self.recent.stale_under(brain_id, t.id, name_exact)]
        recent = await self._recent_thoughts(
            brain_id, lambda name: name == name_exact, skip={t.id for t in indexed}
        )
        return recent + indexed

    async def get_thought_by_name(self, brain_id: str, name_exact: str) -> Thought | None:
        """Get the first thought matching the name exactly.

        Returns None if no thought matches (API returns 404).
        """
        matches = await self._thoughts_named(brain_id, name_exact)
        return matches[0] if matches else None

    async def get_thoughts_by_name(self, brain_id: str, name_exact: str) -> list[Thought]:
        """Get all thoughts matching the name exactly.

        Like :meth:`get_thought_by_name` but returns the full match list (so
        callers can detect ambiguity) instead of collapsing to the first match.
        Returns an empty list if no thought matches (API returns 404).
        """
        return await self._thoughts_named(brain_id, name_exact)

    async def get_types(self, brain_id: str) -> list[Thought]:
        """Get all thought types."""
        _validate_uuid(brain_id, "brain_id")
        data = await self._request("GET", f"/thoughts/{brain_id}/types")
        return [Thought.model_validate(t) for t in data]

    async def get_tags(self, brain_id: str) -> list[Thought]:
        """Get all tags."""
        _validate_uuid(brain_id, "brain_id")
        data = await self._request("GET", f"/thoughts/{brain_id}/tags")
        return [Thought.model_validate(t) for t in data]

    # Link Operations

    async def create_link(self, brain_id: str, link_data: dict[str, Any]) -> dict[str, Any]:
        """Create a new link.

        Returns a dict with at least 'id' field. The API may return minimal data,
        so we return the raw response instead of validating as a full Link.
        """
        _validate_uuid(brain_id, "brain_id")
        data = await self._request("POST", f"/links/{brain_id}", json_data=link_data)
        return data

    async def get_link(self, brain_id: str, link_id: str) -> Link:
        """Get link details."""
        _validate_uuid(brain_id, "brain_id")
        _validate_uuid(link_id, "link_id")
        data = await self._request("GET", f"/links/{brain_id}/{link_id}")
        return Link.model_validate(data)

    async def get_link_between(self, brain_id: str, thought_id_a: str, thought_id_b: str) -> Link | None:
        """The link between two thoughts, read from the command store; None if there is none."""
        _validate_uuid(brain_id, "brain_id")
        _validate_uuid(thought_id_a, "thought_id_a")
        _validate_uuid(thought_id_b, "thought_id_b")
        try:
            data = await self._request("GET", f"/links/{brain_id}/{thought_id_a}/{thought_id_b}")
        except TheBrainNotFoundError:
            return None
        return Link.model_validate(data)

    async def update_link(
        self, brain_id: str, link_id: str, updates: dict[str, Any]
    ) -> dict[str, Any]:
        """Update link using JSON Patch (bare array format)."""
        _validate_uuid(brain_id, "brain_id")
        _validate_uuid(link_id, "link_id")
        patches = [
            {"op": "replace", "path": f"/{key}", "value": value}
            for key, value in updates.items()
        ]
        return await self._patch(f"/links/{brain_id}/{link_id}", patches)

    async def delete_link(self, brain_id: str, link_id: str) -> dict[str, bool]:
        """Delete a link."""
        _validate_uuid(brain_id, "brain_id")
        _validate_uuid(link_id, "link_id")
        return await self._request("DELETE", f"/links/{brain_id}/{link_id}")

    async def delete_link_verified(self, brain_id: str, link_id: str) -> dict[str, Any]:
        """Delete a link with verification on failure.

        TheBrain answers 400 both for a link that is already gone and for one
        it refuses to delete (desktop-synced links). On a 400 the link is read
        back by id:
        - 404 → ghost (stale cache), returns success
        - the link is there → the API won't delete it, raises TheBrainAPIError
        - the read-back itself fails → raises TheBrainAPIError: the delete is
          unconfirmed, so it must not be reported as done
        """
        try:
            return await self.delete_link(brain_id, link_id)
        except TheBrainHTTPError as e:
            if e.status != 400:
                raise
            try:
                await self.get_link(brain_id, link_id)
            except TheBrainNotFoundError:
                return {"success": True, "ghost": True}
            except TheBrainAPIError as read_error:
                raise TheBrainAPIError(
                    f"TheBrain refused to delete link {link_id} (HTTP 400), and reading "
                    f"it back to check whether it is already gone failed: {read_error}"
                ) from e
            raise TheBrainAPIError(
                f"TheBrain API refused to delete link {link_id}. "
                f"Links synced from the desktop app cannot be deleted via the API. "
                f"Delete this link from the TheBrain desktop application instead."
            ) from e

    # Attachment Operations

    async def add_file_attachment(
        self, brain_id: str, thought_id: str, file_path: str, file_name: str | None = None
    ) -> dict[str, Any]:
        """Add file attachment to thought."""
        _validate_uuid(brain_id, "brain_id")
        _validate_uuid(thought_id, "thought_id")
        path = Path(file_path)
        if not path.exists():
            raise TheBrainAPIError(f"File not found: {file_path}")

        # Determine MIME type
        mime_type = MIME_TYPES.get(path.suffix.lower())
        if not mime_type:
            mime_type, _ = mimetypes.guess_type(file_path)
        mime_type = mime_type or "application/octet-stream"

        actual_file_name = file_name or path.name

        with open(file_path, "rb") as f:
            files = {"file": (actual_file_name, f, mime_type)}
            return await self._request(
                "POST", f"/attachments/{brain_id}/{thought_id}/file", files=files
            )

    async def add_url_attachment(
        self, brain_id: str, thought_id: str, url: str, name: str | None = None
    ) -> dict[str, Any]:
        """Add URL attachment to thought."""
        _validate_uuid(brain_id, "brain_id")
        _validate_uuid(thought_id, "thought_id")
        params = {"url": url}
        if name:
            params["name"] = name
        try:
            return await self._request(
                "POST", f"/attachments/{brain_id}/{thought_id}/url", params=params
            )
        except TheBrainHTTPError as e:
            existing = _already_attached(e)
            if existing is None:
                raise
            return {"id": existing, "alreadyAttached": True}

    async def get_attachment(self, brain_id: str, attachment_id: str) -> Attachment:
        """Get attachment metadata."""
        _validate_uuid(brain_id, "brain_id")
        _validate_uuid(attachment_id, "attachment_id")
        data = await self._request("GET", f"/attachments/{brain_id}/{attachment_id}/metadata")
        return Attachment.model_validate(data)

    async def get_attachment_content(self, brain_id: str, attachment_id: str) -> bytes:
        """Get attachment content."""
        _validate_uuid(brain_id, "brain_id")
        _validate_uuid(attachment_id, "attachment_id")
        return await self._request("GET", f"/attachments/{brain_id}/{attachment_id}/file-content")

    async def delete_attachment(self, brain_id: str, attachment_id: str) -> dict[str, bool]:
        """Delete an attachment."""
        _validate_uuid(brain_id, "brain_id")
        _validate_uuid(attachment_id, "attachment_id")
        return await self._request("DELETE", f"/attachments/{brain_id}/{attachment_id}")

    async def list_attachments(self, brain_id: str, thought_id: str) -> list[Attachment]:
        """List all attachments for a thought."""
        _validate_uuid(brain_id, "brain_id")
        _validate_uuid(thought_id, "thought_id")
        data = await self._request("GET", f"/thoughts/{brain_id}/{thought_id}/attachments")
        return [Attachment.model_validate(att) for att in data]

    # Note Operations

    async def get_note(self, brain_id: str, thought_id: str, format: str = "markdown") -> Note:
        """Get note content."""
        _validate_uuid(brain_id, "brain_id")
        _validate_uuid(thought_id, "thought_id")
        endpoint = {
            "html": f"/notes/{brain_id}/{thought_id}/html",
            "text": f"/notes/{brain_id}/{thought_id}/text",
            "markdown": f"/notes/{brain_id}/{thought_id}",
        }.get(format, f"/notes/{brain_id}/{thought_id}")

        data = await self._request("GET", endpoint)
        return Note.model_validate(data)

    async def create_or_update_note(
        self, brain_id: str, thought_id: str, markdown: str
    ) -> dict[str, Any]:
        """Create or update a note."""
        _validate_uuid(brain_id, "brain_id")
        _validate_uuid(thought_id, "thought_id")
        return await self._request(
            "POST", f"/notes/{brain_id}/{thought_id}/update", json_data={"markdown": markdown}
        )

    async def append_to_note(
        self, brain_id: str, thought_id: str, markdown: str
    ) -> dict[str, Any]:
        """Append content to a note."""
        _validate_uuid(brain_id, "brain_id")
        _validate_uuid(thought_id, "thought_id")
        return await self._request(
            "POST", f"/notes/{brain_id}/{thought_id}/append", json_data={"markdown": markdown}
        )
