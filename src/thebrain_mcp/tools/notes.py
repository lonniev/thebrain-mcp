"""Note operation tools for TheBrain MCP server."""

import logging
from collections.abc import Awaitable
from typing import Any

from thebrain_mcp.api.client import TheBrainAPI, TheBrainAPIError
from thebrain_mcp.api.models import Note
from thebrain_mcp.api.retry import may_have_applied
from thebrain_mcp.tools.outcome import confirm_write, poll
from thebrain_mcp.tools.wikilinks import resolve_wikilinks

logger = logging.getLogger(__name__)


async def get_note_tool(
    api: TheBrainAPI,
    brain_id: str,
    thought_id: str,
    format: str = "markdown",
) -> dict[str, Any]:
    """Get the note content for a thought.

    Args:
        api: TheBrain API client
        brain_id: The ID of the brain
        thought_id: The ID of the thought
        format: Output format (markdown, html, or text)

    Returns:
        Dictionary with success status and note content
    """
    try:
        note = await api.get_note(brain_id, thought_id, format)

        # Get content based on format
        content = ""
        if format == "markdown":
            content = note.markdown or ""
        elif format == "html":
            content = note.html or ""
        elif format == "text":
            content = note.text or ""
        else:
            content = note.markdown or note.text or ""

        return {
            "success": True,
            "note": {
                "brainId": note.brain_id,
                "thoughtId": note.source_id,
                "format": format,
                "content": content,
                "modificationDateTime": (
                    note.modification_date_time.isoformat()
                    if note.modification_date_time
                    else None
                ),
            },
        }
    except TheBrainAPIError as e:
        return {"success": False, "error": str(e)}


async def create_or_update_note_tool(
    api: TheBrainAPI,
    brain_id: str,
    thought_id: str,
    markdown: str,
) -> dict[str, Any]:
    """Create or update a note with markdown content.

    Args:
        api: TheBrain API client
        brain_id: The ID of the brain
        thought_id: The ID of the thought
        markdown: Markdown content for the note

    Returns:
        Dictionary with success status and message
    """
    try:
        resolved, unresolved = await resolve_wikilinks(api, brain_id, markdown)
        await api.create_or_update_note(brain_id, thought_id, resolved)

        result: dict[str, Any] = {
            "success": True,
            "status": await confirm_write(
                api,
                lambda: api.get_note(brain_id, thought_id),
                lambda note: (note.markdown or "").strip() == resolved.strip(),
            ),
            "message": f"Note for thought {thought_id} updated successfully",
            "thoughtId": thought_id,
        }
        if unresolved:
            result["unresolved"] = unresolved
        return result
    except TheBrainAPIError as e:
        return {"success": False, "error": str(e)}


async def append_to_note_tool(
    api: TheBrainAPI,
    brain_id: str,
    thought_id: str,
    markdown: str,
) -> dict[str, Any]:
    """Append content to an existing note.

    Args:
        api: TheBrain API client
        brain_id: The ID of the brain
        thought_id: The ID of the thought
        markdown: Markdown content to append

    Returns:
        Dictionary with success status and message
    """
    try:
        resolved, unresolved = await resolve_wikilinks(api, brain_id, markdown)
        # Appending is not idempotent (D12), so the note is read first: a send
        # whose answer was lost is then checked against it before any resend.
        # If it can't be read, the append goes ahead but is never resent.
        before: str | None
        try:
            before = (await api.get_note(brain_id, thought_id)).markdown or ""
        except TheBrainAPIError as e:
            logger.info("Note of %s unreadable before an append: %s", thought_id, e)
            before = None

        def read() -> Awaitable[Note]:
            return api.get_note(brain_id, thought_id)

        def appended(note: Note) -> bool:
            after = note.markdown or ""
            return after != before and after.rstrip().endswith(resolved.strip())

        try:
            await api.append_to_note(brain_id, thought_id, resolved)
        except TheBrainAPIError as e:
            if not may_have_applied(e):
                raise
            note, landed = await poll(api, read, appended)
            if not landed:
                if before is None or note is None or (note.markdown or "") != before:
                    raise
                logger.warning("Append to %s failed (%s) and did not land; sending it again",
                               thought_id, e)
                await api.append_to_note(brain_id, thought_id, resolved)

        result: dict[str, Any] = {
            "success": True,
            "status": await confirm_write(api, read, appended),
            "message": f"Content appended to note for thought {thought_id}",
            "thoughtId": thought_id,
        }
        if unresolved:
            result["unresolved"] = unresolved
        return result
    except TheBrainAPIError as e:
        return {"success": False, "error": str(e)}
