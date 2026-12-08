"""Pin today's behaviour of the composite writers — BrainQuery, event_for_person and
scan_orphans — against the fake TheBrain.

Characterization tests — see tests/test_pinned_thought_tools.py for the convention.
The duplicate creations (D4) came from resolving "does it exist?" through the name
index, which TheBrain documents as lagging writes by up to 15 seconds; the tests
that pinned them now pin the fix.
"""

from tests.fakes.fake_brain import BRAIN_ID, FakeBrain
from thebrain_mcp.api.client import TheBrainAPI
from thebrain_mcp.brainquery import execute, parse
from thebrain_mcp.tools.orphanage import TODO_TAG_ID, scan_orphans_tool
from thebrain_mcp.tools.whowhen import event_for_person_tool


async def bql(api: TheBrainAPI, query: str, *, confirm: bool = False) -> dict:
    """Run a BrainQuery the way the brain_query tool does."""
    parsed = parse(query)
    if parsed.action == "match_delete":
        parsed.confirm_delete = confirm
    return (await execute(api, BRAIN_ID, parsed)).to_dict()


class TestBrainQueryWrites:
    async def test_create_child_under_matched_parent(self, brain_api, fake_brain: FakeBrain):
        fake_brain.seed_thought("Projects")

        result = await bql(
            brain_api, 'MATCH (p {name: "Projects"}) CREATE (p)-[:CHILD]->(n {name: "Zeta"})'
        )

        assert result["success"] is True
        assert [c["type"] for c in result["created"]] == ["thought"]
        assert len(fake_brain.named("Zeta")) == 1

    async def test_merge_matches_a_settled_thought(self, brain_api, fake_brain: FakeBrain):
        tid = fake_brain.seed_thought("Meeting Notes")

        result = await bql(brain_api, 'MERGE (p {name: "Meeting Notes"}) RETURN p')

        assert result["created"] == [
            {"type": "merge_match", "thoughtId": tid, "name": "Meeting Notes"}
        ]

    async def test_merge_twice_inside_the_index_lag_matches(self, fake_brain: FakeBrain):
        """D4 fixed: the change log finds the first MERGE's thought before the index does."""
        fake_brain.index_lag = 15
        async with TheBrainAPI("k", transport=fake_brain.transport) as api:
            first = await bql(api, 'MERGE (p {name: "Idempotent?"}) RETURN p')
            second = await bql(api, 'MERGE (p {name: "Idempotent?"}) RETURN p')

        assert first["created"][0]["type"] == "merge_create"
        assert second["created"][0]["type"] == "merge_match"
        assert len(fake_brain.named("Idempotent?")) == 1

    async def test_set_type_refusal_is_reported(self, brain_api, fake_brain: FakeBrain):
        """D5 fixed: BQL SET reads a retype back, as update_thought does. The query
        still succeeds overall; the refusal is in the entry and in errors."""
        fake_brain.seed_thought("Person", kind=2)
        tid = fake_brain.seed_thought("Untyped")
        fake_brain.refuse_retype.add(tid)
        fake_brain.refuse_type_link.add(tid)

        result = await bql(brain_api, 'MATCH (p {name: "Untyped"}) SET p:Person RETURN p')

        assert result["success"] is True
        assert result["created"][0]["type"] == "update"
        assert result["created"][0]["typeChangePersisted"] is False
        assert len(result["errors"]) == 1
        assert result["results"]["p"][0]["typeId"] is None
        assert fake_brain.thoughts[tid]["typeId"] is None

    async def test_delete_previews_then_deletes(self, brain_api, fake_brain: FakeBrain):
        tid = fake_brain.seed_thought("Old Note")
        query = 'MATCH (n {name: "Old Note"}) DELETE n'

        preview = await bql(brain_api, query)
        assert preview["action"] == "match_delete_preview"
        assert tid in fake_brain.thoughts

        done = await bql(brain_api, query, confirm=True)

        assert done["deleted"] == [{"type": "thought", "thoughtId": tid, "name": "Old Note"}]
        assert tid not in fake_brain.thoughts

    async def test_delete_relationship(self, brain_api, fake_brain: FakeBrain):
        a, b = fake_brain.seed_thought("Alice"), fake_brain.seed_thought("Bob")
        lid = fake_brain.seed_link(a, b, relation=3)

        result = await bql(
            brain_api, 'MATCH (a {name: "Alice"})-[r:JUMP]->(b {name: "Bob"}) DELETE r',
            confirm=True,
        )

        assert result["deleted"][0]["linkId"] == lid
        assert lid not in fake_brain.links


class TestEventForPerson:
    async def test_creates_person_calendar_and_event(self, brain_api, fake_brain: FakeBrain):
        fake_brain.seed_thought("Person", kind=2)
        fake_brain.seed_thought("Event", kind=2)

        result = await event_for_person_tool(brain_api, BRAIN_ID, "2026-12-08", "Ada Lovelace")

        assert result["success"] is True
        assert result["person_created"] is True
        assert result["calendar_created"] == {"year": True, "month": True, "day": True}
        assert result["event_name"] == "2026,December,08, Event with Ada Lovelace, Ada Lovelace"

    async def test_second_event_inside_the_index_lag_reuses_person_and_calendar(
        self, fake_brain: FakeBrain
    ):
        """D4 fixed: the person and each calendar level are found under their parent."""
        fake_brain.seed_thought("Person", kind=2)
        fake_brain.index_lag = 15
        async with TheBrainAPI("k", transport=fake_brain.transport) as api:
            await event_for_person_tool(api, BRAIN_ID, "2026-12-08", "Ada Lovelace")
            again = await event_for_person_tool(api, BRAIN_ID, "2026-12-08", "Ada Lovelace")

        assert again["person_created"] is False
        assert again["calendar_created"] == {"year": False, "month": False, "day": False}
        assert len(fake_brain.named("Ada Lovelace")) == 1
        assert len(fake_brain.named("8, December, 2026")) == 1
        assert len(fake_brain.named("2026")) == 1


class TestScanOrphans:
    async def test_adopts_orphans_into_a_new_orphanage(self, brain_api, fake_brain: FakeBrain):
        fake_brain.seed_thought("@todo", thought_id=TODO_TAG_ID, kind=4)
        await brain_api.create_thought(BRAIN_ID, {"name": "Lost", "kind": 1, "acType": 0})

        result = await scan_orphans_tool(brain_api, BRAIN_ID, dry_run=False)

        assert result["success"] is True
        assert result["adopted"] == 1
        (lost,) = fake_brain.named("Lost")
        assert lost["label"].startswith("Orphaned: ")
        assert len(fake_brain.named("Orphanage")) == 1

    async def test_rescan_inside_the_index_lag_reuses_the_orphanage(
        self, fake_brain: FakeBrain
    ):
        """D4 fixed: the Orphanage is found under home before the index has it."""
        fake_brain.seed_thought("@todo", thought_id=TODO_TAG_ID, kind=4)
        fake_brain.index_lag = 15
        async with TheBrainAPI("k", transport=fake_brain.transport) as api:
            await api.create_thought(BRAIN_ID, {"name": "Lost 1", "kind": 1, "acType": 0})
            await scan_orphans_tool(api, BRAIN_ID, dry_run=False)
            await api.create_thought(BRAIN_ID, {"name": "Lost 2", "kind": 1, "acType": 0})
            await scan_orphans_tool(api, BRAIN_ID, dry_run=False)

        assert len(fake_brain.named("Orphanage")) == 1
