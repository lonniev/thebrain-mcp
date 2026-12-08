"""Morpher tool: atomically reparent and/or retype a thought.

The reparent link-surgery is exposed as :func:`reparent_thought` so other
tools (notably ``update_thought``) can reuse the exact same logic instead of
duplicating it.
"""

import logging
from typing import Any

from thebrain_mcp.api.client import TheBrainAPI, TheBrainAPIError
from thebrain_mcp.api.models import Thought
from thebrain_mcp.tools.outcome import ACCEPTED_PENDING, CONFIRMED, confirm_gone, poll
from thebrain_mcp.tools.stats import change_confirmed, since_marker
from thebrain_mcp.utils.constants import ModificationType

logger = logging.getLogger(__name__)


async def reparent_thought(
    api: TheBrainAPI,
    brain_id: str,
    thought_id: str,
    new_parent_id: str,
    graph: Any,
    type_id: str | None = None,
) -> dict[str, Any]:
    """Replace a thought's parent link(s) with a single new parent.

    A thought with one parent link has that link moved to ``new_parent_id``
    with a single PATCH of its ``thoughtIdA`` (the link keeps its id, name and
    colour). Otherwise, or if that PATCH fails, every existing parent
    child-link (relation==1) is deleted and one new child-link is created from
    ``new_parent_id``. This *replaces* the parent — it does not add another.

    TheBrain records a thought's type as a child-link from the type thought,
    so the type shows up among the graph's parents. That link is left alone:
    moving a thought never clears its type.

    Args:
        api: TheBrain API client
        brain_id: The ID of the brain
        thought_id: The thought to reparent
        new_parent_id: The new parent thought ID
        graph: The thought's already-fetched graph (parents + links)
        type_id: A type just set on the thought, which the fetched graph may
            not show yet; its link is kept like the graph's own type

    Returns:
        Reparent-info dict: ``old_parents``, ``new_parent_id``,
        ``deleted_links``, ``created_link_id`` and ``moved_link_id`` (the
        link a one-PATCH move kept; None when the links were replaced).

    Raises:
        TheBrainAPIError: if any existing parent link cannot be deleted, or
            if the new parent link cannot be created. Reparenting is atomic:
            when an old parent link is undeletable the new link is never
            created and any already-deleted links are restored, so the
            thought is left with its original parent rather than in a
            half-moved state that reads back as unchanged.
    """
    type_ids = {
        t for t in (
            type_id,
            graph.active_thought.type_id,
            graph.type.id if getattr(graph, "type", None) else None,
        ) if t
    }
    parents = [p for p in (graph.parents or []) if p.id not in type_ids]
    old_parents = [{"id": p.id, "name": p.name} for p in parents]
    parent_ids = {p.id for p in parents}

    # Find parent links: relation==1 (Child), thoughtIdA is a parent, thoughtIdB is our thought
    parent_links = [
        link for link in (graph.links or [])
        if link.relation == 1
        and link.thought_id_a in parent_ids
        and link.thought_id_b == thought_id
    ]

    if len(parent_links) == 1:
        (only,) = parent_links
        try:
            await api.update_link(brain_id, only.id, {"thoughtIdA": new_parent_id})
        except TheBrainAPIError as e:
            # Whether or not it landed, replacing the link below ends the same way.
            logger.warning("Moving link %s failed; replacing it instead: %s", only.id, e)
        else:
            return {
                "old_parents": old_parents,
                "new_parent_id": new_parent_id,
                "deleted_links": [],
                "created_link_id": None,
                "moved_link_id": only.id,
            }

    # Phase 1 — try to delete every old parent link, tracking which genuinely
    # deleted (candidates for rollback), which were ghosts (already gone), and
    # which the API refuses to delete (desktop-synced links).
    deleted_link_ids = []
    deleted_links = []  # real deletions only, kept for rollback
    undeletable_link_ids = []
    for link in parent_links:
        try:
            outcome = await api.delete_link_verified(brain_id, link.id)
        except TheBrainAPIError as e:
            # Link exists but API won't delete it — not a ghost
            logger.warning("Cannot delete link %s: %s", link.id, e)
            undeletable_link_ids.append(link.id)
            continue
        deleted_link_ids.append(link.id)
        if not outcome.get("ghost"):
            deleted_links.append(link)

    # Phase 2 — if any old parent link is undeletable the move cannot persist
    # (the read path would still resolve the surviving parent). Roll back the
    # deletions we did make and fail loudly rather than reporting a success
    # that silently reverts.
    if undeletable_link_ids:
        for link in deleted_links:
            try:
                await api.create_link(brain_id, {
                    "thoughtIdA": link.thought_id_a,
                    "thoughtIdB": link.thought_id_b,
                    "relation": link.relation,
                })
            except TheBrainAPIError as restore_error:
                logger.error(
                    "Rollback failed: could not restore parent link %s: %s",
                    link.id, restore_error,
                )
        raise TheBrainAPIError(
            "Reparent aborted: TheBrain API refused to delete existing parent "
            f"link(s) {undeletable_link_ids}, so the move cannot persist. "
            "These are typically links synced from the desktop app; delete them "
            "from the TheBrain desktop application, then retry."
        )

    # Phase 3 — old parents cleared; attach the new one.
    new_link = await api.create_link(brain_id, {
        "thoughtIdA": new_parent_id,
        "thoughtIdB": thought_id,
        "relation": 1,
    })

    return {
        "old_parents": old_parents,
        "new_parent_id": new_parent_id,
        "deleted_links": deleted_link_ids,
        "created_link_id": new_link.get("id"),
        "moved_link_id": None,
    }


async def retype_persisted(
    api: TheBrainAPI, brain_id: str, thought_id: str, expected_type_id: str
) -> bool:
    """Read the thought back by id until its type is ``expected_type_id``.

    TheBrain's PATCH endpoint accepts a ``typeId`` change and returns success
    even when it silently declines to persist it (issue #187). Callers must
    therefore verify the write rather than trust the 2xx response.

    Args:
        api: TheBrain API client
        brain_id: The ID of the brain
        thought_id: The thought that was retyped
        expected_type_id: The type ID that should now be set

    Returns:
        True once the thought's type reads back as ``expected_type_id``;
        False if it still differs when the polling budget runs out.

    Raises:
        TheBrainAPIError: if no read-back succeeded at all.
    """
    thought, persisted = await poll(
        api,
        lambda: api.get_thought(brain_id, thought_id),
        lambda t: t.type_id == expected_type_id,
    )
    if thought is None:
        raise TheBrainAPIError(
            f"Could not read thought {thought_id} back to check its type change."
        )
    return persisted


async def retype_by_link(
    api: TheBrainAPI, brain_id: str, thought_id: str, type_id: str
) -> Thought | None:
    """Set a thought's type with a type link, for when a PATCH of ``typeId`` didn't.

    POSTing a ``relation`` 2 link from the thought to a type thought sets the
    thought's type, replacing the one it had (documented in API v1 and v2).
    Called only after a PATCH retype was refused (issue #187).

    Returns:
        The thought read back with the new type, or None if it still lacks it
        (or the link could not be posted).
    """
    try:
        await api.create_link(
            brain_id, {"thoughtIdA": thought_id, "thoughtIdB": type_id, "relation": 2}
        )
    except TheBrainAPIError as e:
        logger.warning("Type link %s -> %s failed: %s", thought_id, type_id, e)
        return None
    thought, persisted = await poll(
        api,
        lambda: api.get_thought(brain_id, thought_id),
        lambda t: t.type_id == type_id,
    )
    return thought if persisted else None


async def reparent_confirmed(api: TheBrainAPI, brain_id: str, reparent: dict[str, Any]) -> bool:
    """Whether reads by id show the new parent link and none of the old ones."""
    new_link_id = reparent["moved_link_id"] or reparent["created_link_id"]
    if new_link_id is None:
        return False
    _, linked = await poll(
        api,
        lambda: api.get_link(brain_id, new_link_id),
        lambda link: link.thought_id_a == reparent["new_parent_id"] and link.relation == 1,
    )
    if not linked:
        return False
    for old_link_id in reparent["deleted_links"]:
        gone = await confirm_gone(api, lambda lid=old_link_id: api.get_link(brain_id, lid))
        if gone != CONFIRMED:
            return False
    return True


async def morpher_tool(
    api: TheBrainAPI,
    brain_id: str,
    thought_id: str,
    new_parent_id: str | None = None,
    new_type_id: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Reparent and/or retype a thought in a single orchestrated operation.

    Reparenting *replaces* the thought's existing parent link (the old parent
    child-link is deleted and a new one created); it does not add an
    additional parent.

    Args:
        api: TheBrain API client
        brain_id: The ID of the brain
        thought_id: The thought to morph
        new_parent_id: New parent thought ID (replaces all current parents)
        new_type_id: New type ID to assign

    Returns:
        Summary dict with old/new parents, old/new type, and links modified
    """
    if not new_parent_id and not new_type_id:
        return {
            "success": False,
            "error": "At least one of new_parent_id or new_type_id must be provided.",
        }

    # Marker for an optional change-log confirmation, captured before any write.
    since = since_marker() if confirm else None

    try:
        graph = await api.get_thought_graph(brain_id, thought_id)
    except TheBrainAPIError as e:
        return {"success": False, "error": str(e)}

    result: dict[str, Any] = {"success": True, "thought_id": thought_id}
    confirmed = True

    # --- Reparent ---
    if new_parent_id:
        try:
            result["reparent"] = await reparent_thought(
                api, brain_id, thought_id, new_parent_id, graph
            )
            confirmed = await reparent_confirmed(api, brain_id, result["reparent"])
        except TheBrainAPIError as e:
            return {"success": False, "error": str(e)}

    # --- Retype ---
    if new_type_id:
        old_type_id = graph.active_thought.type_id
        try:
            await api.update_thought(brain_id, thought_id, {"typeId": new_type_id})
            persisted = await retype_persisted(api, brain_id, thought_id, new_type_id)
        except TheBrainAPIError as e:
            return {"success": False, "error": str(e)}

        result["retype"] = {
            "old_type_id": old_type_id,
            "new_type_id": new_type_id,
            "persisted": persisted,
        }
        if not persisted and await retype_by_link(api, brain_id, thought_id, new_type_id):
            result["retype"].update(persisted=True, via="type_link")
            persisted = True
        if not persisted:
            result["success"] = False
            result["error"] = (
                f"Retype did not persist: thought {thought_id} still has type "
                f"{old_type_id!r} after a request to set {new_type_id!r}. TheBrain "
                "accepted the request but did not apply the type change, nor did "
                "a type link set it."
            )

    if result["success"]:
        result["status"] = CONFIRMED if confirmed else ACCEPTED_PENDING

    # Optional: prove the link/type surgery against the authoritative change-log
    # (the graph trails them, and the change-log records old and new values).
    if confirm and since is not None:
        confirmation: dict[str, Any] = {}
        if new_parent_id:
            confirmation["reparent"] = await change_confirmed(
                api, brain_id, thought_id,
                [ModificationType.MOVED_LINK, ModificationType.CREATED,
                 ModificationType.DELETED],
                since, match_link_endpoints=True,
            )
        if new_type_id:
            confirmation["retype"] = await change_confirmed(
                api, brain_id, thought_id, [ModificationType.SET_TYPE], since
            )
        if confirmation:
            result["confirmation"] = confirmation

    return result
