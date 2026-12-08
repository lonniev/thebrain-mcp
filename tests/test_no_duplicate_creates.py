"""Creates never make a twin (D1, D4): find-or-create looks where a new thought
shows first, and a create whose answer was lost is looked for before any resend
(fake TheBrain)."""

import httpx

from tests.fakes.fake_brain import BRAIN_ID, EVERY_ATTEMPT, HOME_ID, FakeBrain
from tests.test_pinned_composite_tools import bql
from thebrain_mcp.api.client import TheBrainAPI
from thebrain_mcp.tools.idempotent import create_thought_once, find_named, find_or_create
from thebrain_mcp.tools.outcome import POLL_DELAYS
from thebrain_mcp.tools.thoughts import create_thought_tool

LONG_AGO = "2020-01-01T00:00:00"
ALWAYS = 100


class TestFindNamed:
    async def test_a_child_is_found_under_its_parent_inside_the_index_lag(
        self, brain_api, fake_brain: FakeBrain
    ):
        fake_brain.index_lag = 15
        fake_brain.inject("GET", r"/modifications$", status=503, times=ALWAYS)
        parent = fake_brain.seed_thought("Parent")
        made = await brain_api.create_thought(
            BRAIN_ID, {"name": "Fresh", "kind": 1, "acType": 0,
                       "sourceThoughtId": parent, "relation": 1},
        )

        lookup = await find_named(brain_api, BRAIN_ID, "Fresh", near=parent)

        assert [t.id for t in lookup.thoughts] == [made["id"]]

    async def test_a_deleted_thought_the_graph_still_shows_is_skipped(
        self, brain_api, fake_brain: FakeBrain
    ):
        parent = fake_brain.seed_thought("Parent")
        gone = fake_brain.seed_thought("Gone", parent_id=parent)
        fake_brain.graph_lag = 60
        await brain_api.delete_thought(BRAIN_ID, gone)

        assert gone in {t.id for t in (await brain_api.get_thought_graph(BRAIN_ID, parent)).children}
        assert (await find_named(brain_api, BRAIN_ID, "Gone", near=parent)).thoughts == []

    async def test_the_change_log_finds_a_create_neither_graph_nor_index_shows(
        self, brain_api, fake_brain: FakeBrain
    ):
        fake_brain.index_lag = 15
        async with TheBrainAPI("k", transport=fake_brain.transport) as other_session:
            made = await other_session.create_thought(
                BRAIN_ID, {"name": "Loose", "kind": 1, "acType": 0}
            )

        lookup = await find_named(brain_api, BRAIN_ID, "Loose")

        assert lookup.log_read is True
        assert [t.id for t in lookup.thoughts] == [made["id"]]

    async def test_a_create_that_was_renamed_since_is_not_its_old_name(
        self, brain_api, fake_brain: FakeBrain
    ):
        fake_brain.index_lag = 15
        made = await brain_api.create_thought(BRAIN_ID, {"name": "Draft", "kind": 1, "acType": 0})
        await brain_api.update_thought(BRAIN_ID, made["id"], {"name": "Final"})

        assert (await find_named(brain_api, BRAIN_ID, "Draft")).thoughts == []

    async def test_since_ignores_older_thoughts_of_that_name(
        self, brain_api, fake_brain: FakeBrain
    ):
        fake_brain.seed_thought("Twin", parent_id=HOME_ID, created=LONG_AGO)

        lookup = await find_named(
            brain_api, BRAIN_ID, "Twin", near=HOME_ID, since="2026-01-01T00:00:00"
        )

        assert lookup.thoughts == []


class TestCreateThoughtOnce:
    async def test_a_landed_create_with_an_escaped_name_is_found_and_repaired(
        self, brain_api, fake_brain: FakeBrain
    ):
        """#207: POST stores "R&amp;D"; the repair PATCH never ran because the answer
        was lost, so it is run on the landed thought."""
        fake_brain.inject("POST", r"^/thoughts/", status=500, commit=True)

        made = await create_thought_once(brain_api, BRAIN_ID, {"name": "R&D", "kind": 1, "acType": 0})

        (thought,) = fake_brain.named("R&D")
        assert made == {"id": thought["id"], "name": "R&D", "deduplicated": True}
        assert len(fake_brain.calls("POST", r"^/thoughts/")) == 1

    async def test_a_landed_child_is_found_in_its_parents_graph_without_the_change_log(
        self, brain_api, fake_brain: FakeBrain
    ):
        fake_brain.index_lag = 15
        fake_brain.inject("GET", r"/modifications$", status=503, times=ALWAYS)
        fake_brain.inject("POST", r"^/thoughts/", raises=httpx.ReadTimeout, commit=True)

        made = await create_thought_once(
            brain_api, BRAIN_ID,
            {"name": "Kid", "kind": 1, "acType": 0, "sourceThoughtId": HOME_ID, "relation": 1},
        )

        assert made["deduplicated"] is True
        assert len(fake_brain.named("Kid")) == 1

    async def test_an_older_twin_is_not_mistaken_for_the_landed_create(
        self, brain_api, fake_brain: FakeBrain
    ):
        fake_brain.seed_thought("Twin", parent_id=HOME_ID, created=LONG_AGO)
        fake_brain.inject("POST", r"^/thoughts/", status=503)

        made = await create_thought_once(
            brain_api, BRAIN_ID,
            {"name": "Twin", "kind": 1, "acType": 0, "sourceThoughtId": HOME_ID, "relation": 1},
        )

        assert "deduplicated" not in made
        assert len(fake_brain.named("Twin")) == 2

    async def test_when_nothing_can_prove_it_absent_the_error_stands(
        self, brain_api, fake_brain: FakeBrain
    ):
        fake_brain.inject("GET", r"/modifications$", status=503, times=ALWAYS)
        fake_brain.inject("POST", r"^/thoughts/", status=503)

        result = await create_thought_tool(brain_api, BRAIN_ID, "Unknown")

        assert result["success"] is False
        assert len(fake_brain.calls("POST", r"^/thoughts/")) == 1
        assert [d for d in fake_brain.slept if d in POLL_DELAYS] == list(POLL_DELAYS)

    async def test_a_failure_that_cannot_have_landed_is_not_looked_for(
        self, brain_api, fake_brain: FakeBrain
    ):
        fake_brain.inject("POST", r"^/thoughts/", status=400, body="bad name")

        result = await create_thought_tool(brain_api, BRAIN_ID, "Rejected")

        assert result == {"success": False, "error": "HTTP 400: bad name"}
        assert fake_brain.calls("GET", r"/modifications$") == []

    async def test_a_failed_name_repair_keeps_the_new_id(self, brain_api, fake_brain: FakeBrain):
        """D1: the #207 repair PATCH is a follow-up like the colours."""
        fake_brain.inject("PATCH", r"^/thoughts/", status=503, times=EVERY_ATTEMPT)

        result = await create_thought_tool(brain_api, BRAIN_ID, "A & B")

        (thought,) = [t for t in fake_brain.thoughts.values() if t["id"] != HOME_ID]
        assert thought["name"] == "A &amp; B"
        assert result["success"] is False
        assert result["pending"] == ["name"]
        assert result["thought"] == {"id": thought["id"]}


class TestFindOrCreate:
    async def test_created_then_found(self, brain_api, fake_brain: FakeBrain):
        fake_brain.index_lag = 15
        data = {"name": "Once", "kind": 1, "acType": 0, "sourceThoughtId": HOME_ID, "relation": 1}

        first = await find_or_create(brain_api, BRAIN_ID, data, near=HOME_ID)
        second = await find_or_create(brain_api, BRAIN_ID, data, near=HOME_ID)

        assert first[1] is True
        assert second == (first[0], False)

    async def test_merge_under_a_matched_parent_inside_both_lags(self, brain_api, fake_brain: FakeBrain):
        """The graph lags about 0.5 s and the index 15 s; the change log covers both."""
        fake_brain.graph_lag, fake_brain.index_lag = 0.5, 15
        fake_brain.seed_thought("Projects")
        query = 'MATCH (p {name: "Projects"}) MERGE (p)-[:CHILD]->(t {name: "Zeta"}) RETURN t'

        first = await bql(brain_api, query)
        fake_brain.advance(1)
        second = await bql(brain_api, query)

        assert [c["type"] for c in first["created"]] == ["merge_create", "merge_create_link"]
        assert [c["type"] for c in second["created"]] == ["merge_match", "merge_match_link"]
        assert len(fake_brain.named("Zeta")) == 1
