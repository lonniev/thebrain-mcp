"""TheBrain API client using httpx."""

import json
import mimetypes
import re
from pathlib import Path
from typing import Any

import httpx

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
from thebrain_mcp.utils.constants import MIME_TYPES

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

# Characters TheBrain's POST /thoughts path HTML-entity-encodes in name/label.
# PATCH does not encode them — see issue #207 and docs/upstream-limitations.md.
_HTML_ENTITY_CHARS = frozenset("&<>\"'")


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


class TheBrainAPIError(Exception):
    """TheBrain API error."""

    pass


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
    ) -> None:
        """Initialize TheBrain API client.

        Args:
            api_key: TheBrain API key
            base_url: Base URL for TheBrain API
            transport: Optional httpx transport; tests pass the fake TheBrain's
                MockTransport here. Production uses httpx's default.
        """
        self.api_key = api_key
        self.base_url = base_url
        self.client = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=30.0,
            transport=transport,
        )

    async def close(self) -> None:
        """Close the HTTP client."""
        await self.client.aclose()

    async def __aenter__(self) -> "TheBrainAPI":
        """Async context manager entry."""
        return self

    async def __aexit__(self, *args: Any) -> None:
        """Async context manager exit."""
        await self.close()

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
        try:
            response = await self.client.request(
                method=method,
                url=endpoint,
                json=json_data,
                files=files,
                params=params,
            )
            response.raise_for_status()

            # Handle different response types
            content_type = response.headers.get("content-type", "")

            if "application/json" in content_type:
                return response.json()
            elif method == "DELETE" or response.status_code == 204:
                return {"success": True}
            elif "file-content" in endpoint:
                return response.content
            else:
                return response.text

        except httpx.HTTPStatusError as e:
            raise TheBrainAPIError(_format_http_error(method, endpoint, e)) from e
        except Exception as e:
            raise TheBrainAPIError(f"Request failed: {str(e)}") from e

    async def _patch(self, endpoint: str, operations: list[dict[str, Any]]) -> Any:
        """Send a JSON Patch request (bare array, application/json-patch+json)."""
        try:
            response = await self.client.request(
                method="PATCH",
                url=endpoint,
                content=json.dumps(operations),
                headers={"Content-Type": "application/json-patch+json"},
            )
            response.raise_for_status()
            content_type = response.headers.get("content-type", "")
            if "application/json" in content_type:
                return response.json()
            return response.text
        except httpx.HTTPStatusError as e:
            raise TheBrainAPIError(_format_http_error("PATCH", endpoint, e)) from e
        except Exception as e:
            raise TheBrainAPIError(f"Request failed: {str(e)}") from e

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
        """
        _validate_uuid(brain_id, "brain_id")
        data = await self._request("POST", f"/thoughts/{brain_id}", json_data=thought_data)

        thought_id = data.get("id") if isinstance(data, dict) else None
        if thought_id:
            repairs: dict[str, Any] = {}
            for key in ("name", "label"):
                value = thought_data.get(key)
                if isinstance(value, str) and _field_needs_entity_repair(value):
                    repairs[key] = value
            if repairs:
                await self.update_thought(brain_id, thought_id, repairs)
                # Prefer the caller-supplied (unescaped) fields in the return value
                # so create responses match what get_thought will now return.
                if isinstance(data, dict):
                    data = {**data, **repairs}

        return data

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
        return await self._patch(f"/thoughts/{brain_id}/{thought_id}", patches)

    async def delete_thought(self, brain_id: str, thought_id: str) -> dict[str, bool]:
        """Delete a thought."""
        _validate_uuid(brain_id, "brain_id")
        _validate_uuid(thought_id, "thought_id")
        return await self._request("DELETE", f"/thoughts/{brain_id}/{thought_id}")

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
        return [SearchResult.model_validate(result) for result in data]

    async def get_thought_by_name(self, brain_id: str, name_exact: str) -> Thought | None:
        """Get the first thought matching the name exactly.

        Returns None if no thought matches (API returns 404).
        """
        _validate_uuid(brain_id, "brain_id")
        try:
            response = await self.client.request(
                method="GET",
                url=f"/thoughts/{brain_id}",
                params={"nameExact": name_exact},
            )
            if response.status_code == 404:
                return None
            response.raise_for_status()
            data = response.json()
            if isinstance(data, list):
                return Thought.model_validate(data[0]) if data else None
            return Thought.model_validate(data)
        except httpx.HTTPStatusError as e:
            raise TheBrainAPIError(
                _format_http_error("GET", f"/thoughts/{brain_id}?nameExact", e)
            ) from e
        except Exception as e:
            raise TheBrainAPIError(f"Request failed: {str(e)}") from e

    async def get_thoughts_by_name(self, brain_id: str, name_exact: str) -> list[Thought]:
        """Get all thoughts matching the name exactly.

        Like :meth:`get_thought_by_name` but returns the full match list (so
        callers can detect ambiguity) instead of collapsing to the first match.
        Returns an empty list if no thought matches (API returns 404).
        """
        _validate_uuid(brain_id, "brain_id")
        try:
            response = await self.client.request(
                method="GET",
                url=f"/thoughts/{brain_id}",
                params={"nameExact": name_exact},
            )
            if response.status_code == 404:
                return []
            response.raise_for_status()
            data = response.json()
            if isinstance(data, list):
                return [Thought.model_validate(t) for t in data]
            return [Thought.model_validate(data)]
        except httpx.HTTPStatusError as e:
            raise TheBrainAPIError(
                _format_http_error("GET", f"/thoughts/{brain_id}?nameExact", e)
            ) from e
        except Exception as e:
            raise TheBrainAPIError(f"Request failed: {str(e)}") from e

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

        If DELETE returns 400, checks whether the link still exists:
        - Link gone → ghost (stale cache), returns success
        - Link still exists → API won't delete it, raises TheBrainAPIError
        """
        try:
            return await self.delete_link(brain_id, link_id)
        except TheBrainAPIError as e:
            if "400" not in str(e):
                raise
            # 400 — check if ghost link or genuine API refusal
            try:
                await self.get_link(brain_id, link_id)
            except TheBrainAPIError:
                # Link doesn't exist → ghost link, tolerate
                return {"success": True, "ghost": True}
            # Link still exists → API refuses to delete it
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
        return await self._request(
            "POST", f"/attachments/{brain_id}/{thought_id}/url", params=params
        )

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
