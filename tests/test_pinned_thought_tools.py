"""Pin today's behaviour of the thought write and search tools against the fake TheBrain.

These are characterization tests: they record what the tools do NOW, quirks
included, so the consistency work that follows can't change an answer by
accident. A test named ``test_quirk_*`` pins behaviour we expect to change on
purpose later — when it does, that PR updates the test and says so.
"""

import httpx

from tests.fakes.fake_brain import BRAIN_ID, EVERY_ATTEMPT, HOME_ID, FakeBrain
from thebrain_mcp.api.client import TheBrainAPI
from thebrain_mcp.tools.thoughts import (
    create_thought_tool,
    delete_thought_tool,
    get_thought_by_name_tool,
    get_thought_graph_tool,
    search_thoughts_tool,
    update_thought_tool,
)

EMPTY_500 = (
    "TheBrain API returned HTTP 500 with an empty body for GET /search/{b}. This is an "
    "upstream fault in TheBrain's hosted API (api.bra.in), not in this MCP server — "
    "UUID-addressed reads and all writes are unaffected. The search and name-resolution "
    "endpoints (/search, ?nameExact) are proxied to TheBrain and have no local index to "
    "rebuild. Retry later; if it persists, TheBrain's service is degraded."
).replace("{b}", BRAIN_ID)


class TestCreateThought:
    async def test_creates_child_and_echoes_inputs(self, brain_api, fake_brain: FakeBrain):
        result = await create_thought_tool(
            brain_api, BRAIN_ID, "Alpha", label="first", source_thought_id=HOME_ID
        )

        assert result["success"] is True
        new_id = result["thought"]["id"]
        assert result["thought"] == {
            "id": new_id, "name": "Alpha", "brainId": BRAIN_ID, "kind": 1,
            "kindName": "Normal", "label": "first", "foregroundColor": None,
            "backgroundColor": None, "typeId": None, "acType": 0, "acTypeName": "Public",
        }
        assert fake_brain.thoughts[new_id]["name"] == "Alpha"
        assert any(ln["thoughtIdA"] == HOME_ID and ln["thoughtIdB"] == new_id
                   and ln["relation"] == 1 for ln in fake_brain.links.values())

    async def test_colors_are_a_second_patch(self, brain_api, fake_brain: FakeBrain):
        result = await create_thought_tool(
            brain_api, BRAIN_ID, "Painted", foreground_color="#ff0000"
        )

        assert result["success"] is True
        assert len(fake_brain.calls("PATCH", r"^/thoughts/")) == 1
        assert fake_brain.thoughts[result["thought"]["id"]]["foregroundColor"] == "#ff0000"

    async def test_entity_escaped_name_is_repaired_by_patch(self, brain_api, fake_brain: FakeBrain):
        result = await create_thought_tool(brain_api, BRAIN_ID, "Growth & Adoption")

        assert fake_brain.thoughts[result["thought"]["id"]]["name"] == "Growth & Adoption"

    async def test_failed_follow_up_patch_keeps_the_created_id(
        self, brain_api, fake_brain: FakeBrain
    ):
        """D1 fixed: the POST landed and the colour PATCH kept failing; the failure
        carries the new id and says not to create it again."""
        fake_brain.inject("PATCH", r"^/thoughts/", status=503, body="busy", times=EVERY_ATTEMPT)

        result = await create_thought_tool(
            brain_api, BRAIN_ID, "Orphaned by error", background_color="#00ff00"
        )

        (created,) = fake_brain.named("Orphaned by error")
        assert result == {
            "success": False,
            "error": f"Thought {created['id']} was created, but setting its backgroundColor "
                     "failed: HTTP 503: busy. It exists: do not create it again; update it "
                     "by id instead.",
            "thought": {"id": created["id"]},
            "pending": ["backgroundColor"],
        }

    async def test_a_transient_follow_up_patch_failure_is_retried(
        self, brain_api, fake_brain: FakeBrain
    ):
        fake_brain.inject("PATCH", r"^/thoughts/", status=503, body="busy")

        result = await create_thought_tool(
            brain_api, BRAIN_ID, "Coloured", background_color="#00ff00"
        )

        assert result["success"] is True
        assert fake_brain.thoughts[result["thought"]["id"]]["backgroundColor"] == "#00ff00"

    async def test_timeout_after_commit_finds_the_landed_thought(
        self, brain_api, fake_brain: FakeBrain
    ):
        """The write landed but the answer was lost. The create is NOT resent; the
        landed thought is found and returned."""
        fake_brain.inject("POST", r"^/thoughts/", raises=httpx.ReadTimeout, commit=True)

        result = await create_thought_tool(brain_api, BRAIN_ID, "Landed anyway")

        (landed,) = fake_brain.named("Landed anyway")
        assert result["success"] is True
        assert result["deduplicated"] is True
        assert result["thought"]["id"] == landed["id"]
        assert len(fake_brain.calls("POST", r"^/thoughts/")) == 1


class TestUpdateThought:
    async def test_patches_only_given_fields(self, brain_api, fake_brain: FakeBrain):
        tid = fake_brain.seed_thought("Old", label="keep")

        result = await update_thought_tool(brain_api, BRAIN_ID, tid, name="New")

        assert result == {
            "success": True, "status": "confirmed",
            "message": f"Thought {tid} updated successfully",
            "updates": {"name": "New"},
        }
        assert fake_brain.thoughts[tid]["name"] == "New"
        assert fake_brain.thoughts[tid]["label"] == "keep"

    async def test_silently_refused_retype_is_reported(self, brain_api, fake_brain: FakeBrain):
        type_id = fake_brain.seed_thought("Person", kind=2)
        tid = fake_brain.seed_thought("Ada")
        fake_brain.refuse_retype.add(tid)
        fake_brain.refuse_type_link.add(tid)

        result = await update_thought_tool(brain_api, BRAIN_ID, tid, type_id=type_id)

        assert result["success"] is False
        assert result["typeChangePersisted"] is False

    async def test_scalar_updates_are_read_back(self, brain_api, fake_brain: FakeBrain):
        """D5 fixed: the thought is read back by id to confirm the name changed."""
        tid = fake_brain.seed_thought("Stable")

        result = await update_thought_tool(brain_api, BRAIN_ID, tid, name="Renamed")

        assert result["status"] == "confirmed"
        assert len(fake_brain.calls("GET", rf"^/thoughts/{BRAIN_ID}/{tid}$")) == 1

    async def test_confirm_finds_the_retype_in_the_change_log(
        self, brain_api, fake_brain: FakeBrain
    ):
        type_id = fake_brain.seed_thought("Person", kind=2)
        tid = fake_brain.seed_thought("Grace")

        result = await update_thought_tool(brain_api, BRAIN_ID, tid, type_id=type_id, confirm=True)

        assert result["success"] is True
        assert result["confirmation"]["retype"]["confirmed"] is True


class TestDeleteThought:
    async def test_deletes(self, brain_api, fake_brain: FakeBrain):
        tid = fake_brain.seed_thought("Doomed")

        result = await delete_thought_tool(brain_api, BRAIN_ID, tid, confirm=True)

        assert result["success"] is True
        assert result["message"] == f"Thought {tid} deleted successfully"
        assert result["confirmation"]["confirmed"] is True
        assert tid not in fake_brain.thoughts

    async def test_quirk_deleting_a_gone_thought_is_a_failure(
        self, brain_api, fake_brain: FakeBrain
    ):
        """D2: a delete retried after a lost answer reports failure though the
        thought is gone."""
        gone = "22222222-2222-4222-8222-222222222222"

        result = await delete_thought_tool(brain_api, BRAIN_ID, gone)

        assert result == {
            "success": False,
            "error": f"HTTP 404: (empty body) for DELETE /thoughts/{BRAIN_ID}/{gone}",
        }


class TestSearch:
    async def test_finds_settled_thought(self, brain_api, fake_brain: FakeBrain):
        tid = fake_brain.seed_thought("Claude Thoughts")

        result = await search_thoughts_tool(brain_api, BRAIN_ID, "claude", 10, True)

        assert result == {"success": True, "count": 1, "results": [{
            "thoughtId": tid, "name": "Claude Thoughts", "matchType": "Thought",
            "attachmentId": "00000000-0000-0000-0000-000000000000", "linkId": None,
        }]}

    async def test_new_thought_is_invisible_until_the_index_catches_up(self, fake_brain: FakeBrain):
        """To another session: the writer's own session sees it at once (its overlay)."""
        fake_brain.index_lag = 15
        async with (
            TheBrainAPI("k", transport=fake_brain.transport) as writer,
            TheBrainAPI("k", transport=fake_brain.transport) as reader,
        ):
            await create_thought_tool(writer, BRAIN_ID, "Fresh")

            before = await search_thoughts_tool(reader, BRAIN_ID, "Fresh")
            own = await search_thoughts_tool(writer, BRAIN_ID, "Fresh")
            fake_brain.advance(16)
            after = await search_thoughts_tool(reader, BRAIN_ID, "Fresh")

        assert before["count"] == 0
        assert own["count"] == 1
        assert after["count"] == 1

    async def test_an_empty_body_500_is_retried(self, brain_api, fake_brain: FakeBrain):
        """D2, fixed: one upstream blip used to be one tool failure."""
        tid = fake_brain.seed_thought("Findable")
        fake_brain.inject("GET", r"^/search/", status=500)

        result = await search_thoughts_tool(brain_api, BRAIN_ID, "Findable")

        assert [r["thoughtId"] for r in result["results"]] == [tid]
        assert len(fake_brain.calls("GET", r"^/search/")) == 2

    async def test_a_lasting_500_fails_with_todays_message(
        self, brain_api, fake_brain: FakeBrain
    ):
        fake_brain.inject("GET", r"^/search/", status=500, times=EVERY_ATTEMPT)

        result = await search_thoughts_tool(brain_api, BRAIN_ID, "anything")

        assert result == {"success": False, "error": EMPTY_500}
        assert len(fake_brain.calls("GET", r"^/search/")) == EVERY_ATTEMPT

    async def test_a_429_waits_its_retry_after_then_retries(
        self, brain_api, fake_brain: FakeBrain
    ):
        """D2, fixed: a 429 used to fail at once, ignoring Retry-After."""
        fake_brain.inject("GET", r"^/search/", status=429, headers={"Retry-After": "1"})

        result = await search_thoughts_tool(brain_api, BRAIN_ID, "Home")

        assert result["success"] is True
        assert fake_brain.slept == [1.0]


class TestGetThoughtByName:
    async def test_finds_exact_name(self, brain_api, fake_brain: FakeBrain):
        tid = fake_brain.seed_thought("Social Thoughts")

        result = await get_thought_by_name_tool(brain_api, BRAIN_ID, "Social Thoughts")

        assert result["success"] is True
        assert result["thought"]["id"] == tid

    async def test_miss_during_index_lag(self, fake_brain: FakeBrain):
        """For another session; the writer's own session finds it (its overlay)."""
        fake_brain.index_lag = 15
        async with (
            TheBrainAPI("k", transport=fake_brain.transport) as writer,
            TheBrainAPI("k", transport=fake_brain.transport) as reader,
        ):
            await create_thought_tool(writer, BRAIN_ID, "Just made")
            result = await get_thought_by_name_tool(reader, BRAIN_ID, "Just made")
            own = await get_thought_by_name_tool(writer, BRAIN_ID, "Just made")

        assert result == {"success": False, "error": "No thought found with exact name: Just made"}
        assert own["success"] is True

    async def test_quirk_only_the_first_of_duplicate_names_is_visible(
        self, brain_api, fake_brain: FakeBrain
    ):
        """nameExact answers the first match, so get_thoughts_by_name (and the
        wikilink 'ambiguous' branch built on it) never sees a second one."""
        fake_brain.seed_thought("Twin")
        fake_brain.seed_thought("Twin")

        matches = await brain_api.get_thoughts_by_name(BRAIN_ID, "Twin")

        assert len(matches) == 1


class TestGraph:
    async def test_graph_lags_a_delete(self, fake_brain: FakeBrain):
        fake_brain.graph_lag = 0.5
        child = fake_brain.seed_thought("Short-lived", parent_id=HOME_ID)
        async with TheBrainAPI("k", transport=fake_brain.transport) as api:
            await delete_thought_tool(api, BRAIN_ID, child)
            stale = await get_thought_graph_tool(api, BRAIN_ID, HOME_ID)
            fake_brain.advance(1)
            fresh = await get_thought_graph_tool(api, BRAIN_ID, HOME_ID)

        assert [t["id"] for t in stale["graph"]["children"]] == [child]
        assert fresh["graph"]["children"] == []
