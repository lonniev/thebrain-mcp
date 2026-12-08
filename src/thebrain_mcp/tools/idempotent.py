"""Find-or-create and create without duplicates (D1, D4).

TheBrain's name index lags writes by up to 15 s and its nameExact lookup
answers only the first match, so "look it up by name, create it if missing"
creates a second thought whenever the first is younger than the index. And a
create whose answer was lost (a timeout, a 5xx) may still have landed, so
sending it again can create a twin.

Both are answered the same way: look where a new thought shows up first.

1. The graph of a thought it hangs off (the docs give the graph about 0.5 s
   of lag; it reflects creates promptly even where it lags deletes).
2. The nameExact index.
3. The change log, which is uncached: thoughts CREATED under that name.

Graph and change-log candidates are read back by id, so a thought the graph
still shows after it was deleted is never reused.
"""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass
from typing import Any

from thebrain_mcp.api.client import TheBrainAPI, TheBrainAPIError, TheBrainNotFoundError
from thebrain_mcp.api.models import Thought
from thebrain_mcp.api.retry import may_have_applied
from thebrain_mcp.tools.outcome import poll
from thebrain_mcp.tools.stats import parse_naive, since_marker
from thebrain_mcp.utils.constants import ModificationType, SourceType

logger = logging.getLogger(__name__)

# How far back the change log is searched for a create the name index may not
# show yet: twice the documented index lag.
RECENT_CREATES_SECONDS = 30
RECENT_CREATES_MAX_LOGS = 100

# Where a thought created from a source thought shows in the source's graph,
# by the create's relation (1=Child, 2=Parent, 3=Jump, 4=Sibling).
GRAPH_ATTR_BY_RELATION = {1: "children", 2: "parents", 3: "jumps", 4: "siblings"}


@dataclass
class Lookup:
    """Thoughts found under a name, and whether the change log could be read.

    An empty lookup proves the thought is absent only when ``log_read``: the
    graph and the index can miss a new thought, the change log cannot.
    """

    thoughts: list[Thought]
    log_read: bool


def same_name(stored: str | None, name: str) -> bool:
    """Whether a stored name is *name*; a create may have HTML-escaped it (#207)."""
    return stored is not None and html.unescape(stored) == name


async def find_named(
    api: TheBrainAPI,
    brain_id: str,
    name: str,
    *,
    near: str | None = None,
    relation: int = 1,
    since: str | None = None,
) -> Lookup:
    """Live thoughts named *name*, from the first source that has any.

    Args:
        near: A thought the wanted one hangs off; its graph is searched first.
        relation: How the wanted thought relates to *near* (1 = its child).
        since: Only thoughts created at or after this naive-UTC ISO time count.
            Without it, any thought counts, and the change log is searched
            over the last ``RECENT_CREATES_SECONDS``.
    """
    since_dt = parse_naive(since)

    def fresh(thought: Thought) -> bool:
        created = thought.creation_date_time
        return since_dt is None or created is None or created.replace(tzinfo=None) >= since_dt

    async def live(ids: list[str]) -> list[Thought]:
        found = []
        for thought_id in dict.fromkeys(ids):
            try:
                thought = await api.get_thought(brain_id, thought_id)
            except TheBrainNotFoundError:
                continue
            if same_name(thought.name, name) and fresh(thought):
                found.append(thought)
        return found

    if near is not None:
        try:
            graph = await api.get_thought_graph(brain_id, near)
            neighbours = getattr(graph, GRAPH_ATTR_BY_RELATION[relation]) or []
            if found := await live([t.id for t in neighbours if same_name(t.name, name)]):
                return Lookup(found, log_read=False)
        except TheBrainAPIError as e:
            logger.info("Graph of %s unavailable for a name lookup: %s", near, e)

    try:
        # Trusted as find-or-create always has (first match only, not read
        # back): the index lags deletes no more than it lags creates.
        indexed = await api.get_thought_by_name(brain_id, name)
        if indexed is not None and fresh(indexed):
            return Lookup([indexed], log_read=False)
    except TheBrainAPIError as e:
        logger.info("nameExact lookup of %r failed: %s", name, e)

    try:
        mods = await api.get_brain_modifications(
            brain_id,
            max_logs=RECENT_CREATES_MAX_LOGS,
            start_time=since or since_marker(RECENT_CREATES_SECONDS),
        )
    except TheBrainAPIError as e:
        logger.info("Change log unavailable for a name lookup: %s", e)
        return Lookup([], log_read=False)
    created = [
        m.source_id for m in mods
        if m.mod_type == ModificationType.CREATED
        and m.source_type == SourceType.THOUGHT
        and same_name(m.new_value, name)
    ]
    return Lookup(await live(created), log_read=True)


async def create_thought_once(
    api: TheBrainAPI, brain_id: str, thought_data: dict[str, Any]
) -> dict[str, Any]:
    """``api.create_thought`` that never makes a twin of a create whose answer was lost.

    When the POST fails in a way that may have landed (a 5xx, or a timeout
    after sending), the thought is looked for, polling briefly, before anything
    is sent again. If it landed, its HTML-escape repair (#207) is redone and it
    is returned with ``"deduplicated": True``. If the change log shows it did
    not land, the create is sent once more. Otherwise the original error stands.
    """
    since = since_marker()
    try:
        return await api.create_thought(brain_id, thought_data)
    except TheBrainAPIError as e:
        if not may_have_applied(e):
            raise
        name = thought_data["name"]
        lookup, landed = await poll(
            api,
            lambda: find_named(
                api, brain_id, name,
                near=thought_data.get("sourceThoughtId"),
                relation=thought_data.get("relation") or 1,
                since=since,
            ),
            lambda found: bool(found.thoughts),
        )
        if landed:
            thought = lookup.thoughts[0]
            logger.warning("Create of %r failed (%s) but landed as %s", name, e, thought.id)
            repairs = await api.repair_entities(brain_id, thought.id, thought_data)
            return {"id": thought.id, "name": html.unescape(thought.name), **repairs,
                    "deduplicated": True}
        if lookup is None or not lookup.log_read:
            raise
        logger.warning("Create of %r failed (%s) and did not land; sending it again", name, e)
        return await api.create_thought(brain_id, thought_data)


async def find_or_create(
    api: TheBrainAPI,
    brain_id: str,
    thought_data: dict[str, Any],
    *,
    near: str | None = None,
    relation: int = 1,
) -> tuple[str, bool]:
    """The id of a live thought named ``thought_data["name"]``, creating it if there is none.

    It is looked for near *near* first (see :func:`find_named`); a new one is
    created with ``thought_data`` as given.

    Returns:
        The thought's id and whether it was created.
    """
    lookup = await find_named(api, brain_id, thought_data["name"], near=near, relation=relation)
    if lookup.thoughts:
        return lookup.thoughts[0].id, False
    created = await create_thought_once(api, brain_id, thought_data)
    return created["id"], True
